"""Capture matching, trip grouping and passenger names stay within one account
(D-270): two people on one server who happen to share a booking, travel dates or
a name never reach each other's trips. All data is invented."""
import copy
import os
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sqlalchemy = pytest.importorskip("sqlalchemy")

from app import integrations, scope  # noqa: E402
from app.committing import commit_item, commit_pending  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import SessionLocal, engine  # noqa: E402
from app.models import (Base, HomeProfile, ItemKey, TravelerIdentity,  # noqa: E402
                        TravelItem, Trip, TripActivity, TripTraveler, User)
from app.resolving import resolve_pending  # noqa: E402

NOW = datetime.now(timezone.utc).isoformat()


@pytest.fixture
def s(monkeypatch):
    # This wipes tables, so never on the dev database (run without conftest.py).
    assert "yonder_dev" not in settings.database_url
    Base.metadata.create_all(engine)
    monkeypatch.setattr(settings, "auth_required", True)
    for name in ("airtrail_token", "adventurelog_api_key"):
        monkeypatch.setattr(settings, name, "")

    def clean(session):
        # Child rows first; other files leave captures in the shared database.
        for model in (ItemKey, TravelItem, TripActivity, TripTraveler):
            session.query(model).delete()
        session.commit()

    with SessionLocal() as session:
        clean(session)
        # The people made here go again, or their homes and names would steer
        # other files' tests.
        people = (HomeProfile, User, TravelerIdentity, Trip)
        before = {m: {r[0] for r in session.query(m.id)} for m in people}
        yield session
        session.rollback()
        clean(session)
        for m in people:
            session.query(m).filter(m.id.notin_(before[m])).delete()
        session.commit()


class Person:
    def __init__(self, s, name, trip=None):
        # Letters only: name matching drops digits.
        tag = uuid.uuid4().hex[:8].translate(str.maketrans("0123456789", "ghijklmnop"))
        self.s, self.name = s, f"{name.title()} Tester{tag}"
        t = TravelerIdentity(display_name=self.name, kind="guest")
        s.add(t)
        s.flush()
        self.user = User(username=f"{name}-{tag}", auth_source="local", traveler_id=t.id)
        s.add(self.user)
        s.flush()
        t.owner_id = self.user.id
        self.traveler_id = t.id
        s.add(HomeProfile(kind="home_airport", label=f"home {tag}", iata="YYZ", lat=43.6772,
                          lon=-79.6306, radius_km=50.0, country="CA", traveler_id=t.id))
        self.trip = None
        if trip:
            self.trip = Trip(name=f"{name} trip", start_date=trip[0], end_date=trip[1],
                             owner_id=self.user.id)
            s.add(self.trip)
        s.commit()

    def capture(self, payload):
        item = TravelItem(
            item_type=payload["item_type"], schema_version="1.4.0", owner_id=self.user.id,
            source={"type": "gmail", "ref": uuid.uuid4().hex, "received_at": NOW,
                    "capture_context": {}},
            extraction={"extractor": "llm", "model": "test", "ran_at": NOW,
                        "confidence": 0.9, "payload": copy.deepcopy(payload)},
            status={"extract": "ok", "resolve": "pending"})
        self.s.add(item)
        self.s.commit()
        return item

    def log(self, *payloads):
        """Capture, process, approve and log, as this person's buttons do."""
        items = [self.capture(p) for p in payloads]
        mine = scope.capture_edit_filter(self.user)
        resolve_pending(self.s, item_filter=mine, clients_for=integrations.ClientCache(self.s))
        for i in items:
            i.review = {**(i.review or {}), "required": False, "action_taken": "approved"}
        self.s.commit()
        out = commit_pending(self.s, dry_run=False, item_filter=mine,
                             clients_for=integrations.ClientCache(self.s))
        assert out["writes_failed"] == 0, out
        return items


def _t(local, precision="datetime"):
    return {"local": local, "precision": precision, "origin": "document"}


def _flight(ref, num, frm, to, dep, arr, who):
    return {"item_type": "flight", "booking_status": "confirmed", "booking_reference": ref,
            "travelers": [{"raw_name": who}],
            "flight": {"flight_number": num,
                       "marketing_carrier": {"name": "Test Air", "iata": "TA"},
                       "departure": {"place": {"raw": frm, "iata": frm}, "time": _t(dep)},
                       "arrival": {"place": {"raw": to, "iata": to}, "time": _t(arr)}}}


def _round_trip(ref, to, who):
    n = {"LIS": "1", "CDG": "2"}[to]
    return (_flight(f"{ref}A", f"{n}01", "YYZ", to, "2031-03-01T21:00", "2031-03-02T09:30", who),
            _flight(f"{ref}B", f"{n}02", to, "YYZ", "2031-03-10T12:00", "2031-03-10T15:00", who))


def _hotel(ref="SAME01", status="confirmed"):
    return {"item_type": "lodging", "booking_status": status, "booking_reference": ref,
            "lodging": {"property_name": "Hotel Example",
                        "place": {"raw": "Hotel Example", "name": "Hotel Example",
                                  "city": "Lisbon", "country": "PT", "lat": 38.72, "lon": -9.14},
                        "check_in": _t("2031-03-05", "date"),
                        "check_out": _t("2031-03-08", "date")}}


def _keys_on(s, trip):
    return {a.source_item_key for a in s.query(TripActivity).filter_by(trip_id=trip.id)}


def test_same_home_and_dates_never_share_a_trip(s):
    ana, ben = Person(s, "ana"), Person(s, "ben")
    a = ana.log(*_round_trip("ANA", "LIS", ana.name))
    b = ben.log(*_round_trip("BEN", "CDG", ben.name))

    # Each round trip is one trip of its capturer's, both legs on it.
    hers, his = {i.trip_id for i in a}, {i.trip_id for i in b}
    assert len(hers) == len(his) == 1 and hers != his and None not in hers | his
    for trip_id, owner, other in ((hers.pop(), ana, ben), (his.pop(), ben, ana)):
        trip = s.get(Trip, trip_id)
        assert trip.owner_id == owner.user.id
        assert len(_keys_on(s, trip)) == 2
        assert not scope.can_view_trip(s, other.user, trip)


def test_journeys_ignore_other_peoples_legs(s):
    """An open-ended outbound isn't closed by a stranger's flight home."""
    ana, ben = Person(s, "ana"), Person(s, "ben")
    ana.log(*_round_trip("ANA", "LIS", ana.name))
    out = ben.capture(_round_trip("BEN", "CDG", ben.name)[0])
    resolve_pending(s, item_filter=scope.capture_edit_filter(ben.user),
                    clients_for=integrations.ClientCache(s))
    assert not out.resolution["anchor_eligible"]
    assert not out.resolution.get("mint_yonder_trip")


def test_a_passenger_name_never_lets_a_stranger_in(s):
    span = ("2031-03-01", "2031-03-20")
    ana, zoe = Person(s, "ana", trip=span), Person(s, "zoe")
    ana.log(_flight("ANA9", "301", "YYZ", "LIS", "2031-03-03T21:00", "2031-03-04T09:30",
                    zoe.name))
    assert len(_keys_on(s, ana.trip)) == 1
    assert s.get(TripTraveler, {"trip_id": ana.trip.id, "traveler_id": zoe.traveler_id}) is None
    assert not scope.can_view_trip(s, zoe.user, ana.trip)


def test_a_companion_named_on_the_booking_still_joins(s):
    """YONDER-340 is kept for people the capturer already travels with (D-265)."""
    ana = Person(s, "ana", trip=("2031-03-01", "2031-03-20"))
    cam = Person(s, "cam")
    earlier = Trip(name="Earlier", start_date="2030-01-01", end_date="2030-01-05",
                   owner_id=ana.user.id)
    s.add(earlier)
    s.flush()
    s.add(TripTraveler(trip_id=earlier.id, traveler_id=cam.traveler_id, role="companion"))
    s.commit()
    ana.log(_flight("ANA9", "301", "YYZ", "LIS", "2031-03-03T21:00", "2031-03-04T09:30",
                    cam.name))
    assert scope.can_edit_trip(s, cam.user, ana.trip)


def test_the_same_booking_reaches_each_persons_trip(s):
    span = ("2031-03-01", "2031-03-20")
    ana, ben = Person(s, "ana", trip=span), Person(s, "ben", trip=span)
    ana.log(_hotel())
    first, again = ben.log(_hotel(), _hotel())
    assert first.revision["action"] == "create" and not first.revision.get("prior_item_id")
    assert again.revision["action"] == "no_change"          # his own copy still collapses
    assert again.revision["prior_item_id"] == first.id
    assert _keys_on(s, ana.trip) == _keys_on(s, ben.trip) == {"lodging:conf:SAME01"}

    # A cancellation acts on the canceller's booking only.
    cancelled, = ben.log(_hotel(status="cancelled"))
    assert cancelled.revision["prior_item_id"] in (first.id, again.id)
    assert _keys_on(s, ana.trip) and not _keys_on(s, ben.trip)


def test_logging_refuses_a_trip_the_capturer_cant_file_into(s):
    """A link left over from before D-270, or from a trip they've since left."""
    span = ("2031-03-01", "2031-03-20")
    ana, ben = Person(s, "ana", trip=span), Person(s, "ben", trip=span)
    item = ben.capture(_hotel())
    resolve_pending(s, item_filter=scope.capture_edit_filter(ben.user),
                    clients_for=integrations.ClientCache(s))
    item.trip_id = ana.trip.id
    s.commit()
    for dry_run in (True, False):
        out = commit_item(s, item, None, None, dry_run=dry_run, external=False)
        row = next(r for r in out["results"] if r["target"] == "yonder.activity")
        assert not row["ok"] and "trip" in row["error"]
    assert not _keys_on(s, ana.trip)


def test_with_sign_in_off_captures_still_match_as_one_person(s, monkeypatch):
    monkeypatch.setattr(settings, "auth_required", False)
    ana = Person(s, "ana")
    first, second = ana.capture(_hotel()), ana.capture(_hotel())
    first.owner_id = None               # e.g. an ingest key with no user
    s.commit()
    resolve_pending(s)
    assert second.revision["prior_item_id"] == first.id


def test_check_crossed_finds_what_was_left_behind(s):
    from app import crossed
    ana, ben, zoe = Person(s, "ana"), Person(s, "ben"), Person(s, "zoe")
    a = ana.log(*_round_trip("ANA", "LIS", zoe.name))
    b = ben.log(*_round_trip("BEN", "CDG", ben.name))
    assert crossed.find(s) == {"filed": [], "named": [], "unlogged": []}

    # Put things the way the old code left them.
    trip = s.get(Trip, a[0].trip_id)
    for i in b:
        i.trip_id = trip.id
        i.resolution = {k: v for k, v in i.resolution.items() if k != "yonder_trip_id"}
    for p in (ben, zoe):
        s.add(TripTraveler(trip_id=trip.id, traveler_id=p.traveler_id, role="companion"))
    b[0].revision = {**b[0].revision, "prior_item_id": a[0].id}
    s.commit()
    found = crossed.find(s)
    assert found["filed"] == [(trip.id, ana.user.id, ben.user.id)]
    assert found["named"] == [(trip.id, ana.user.id, zoe.user.id)]
    assert found["unlogged"] == [(b[0].id, ben.user.id, ana.user.id)]
    text = crossed.report(s)
    assert ben.user.username in text and trip.name not in text      # D-211: ids only


def test_migration_0064_gives_each_owner_their_key(tmp_path):
    db = tmp_path / "mig.db"
    env = {**os.environ, "TX_DATABASE_URL": f"sqlite:///{db}"}

    def alembic(*args):
        r = subprocess.run([sys.executable, "-m", "alembic", *args], cwd=ROOT, env=env,
                           capture_output=True, text=True)
        assert r.returncode == 0, r.stderr[-2000:]

    alembic("upgrade", "head")
    alembic("downgrade", "0063")                # the old constraint is back
    eng = sqlalchemy.create_engine(f"sqlite:///{db}")
    with eng.begin() as c:
        for iid, owner, at in (("a1", "ana", "2031-01-01"), ("b1", "ben", "2031-01-02"),
                               ("b2", "ben", "2031-01-03"), ("n1", None, "2031-01-04")):
            c.execute(sqlalchemy.text(
                "INSERT INTO travel_items (id, owner_id, canonical_key, created_at, updated_at) "
                "VALUES (:i, :o, 'lodging:conf:SAME01', :t, :t)"), {"i": iid, "o": owner, "t": at})
        c.execute(sqlalchemy.text("INSERT INTO item_keys (item_id, key, kind) "
                                  "VALUES ('a1', 'lodging:conf:SAME01', 'primary')"))
    alembic("upgrade", "head")
    with eng.begin() as c:
        got = {r[0] for r in c.execute(sqlalchemy.text("SELECT item_id FROM item_keys"))}
    assert got == {"a1", "b1"}
    alembic("downgrade", "0063")
    with eng.begin() as c:
        assert [r[0] for r in c.execute(sqlalchemy.text("SELECT item_id FROM item_keys"))] == ["a1"]


def _priced(status="confirmed"):
    return {**_hotel(status=status), "payment": {"total": {"amount": 300.0, "currency": "EUR"},
                                                 "paid": {"amount": 300.0, "currency": "EUR"}}}


def test_companions_booking_on_their_shared_trip_is_there_once(s):
    """Both capture the booking they share: one timeline item, its cost once."""
    from app.models import TripBudgetItem, TripExpense
    ana, ben = Person(s, "ana", trip=("2031-03-01", "2031-03-20")), Person(s, "ben")
    for p in (ana, ben):
        s.add(TripTraveler(trip_id=ana.trip.id, traveler_id=p.traveler_id, role="companion"))
    s.commit()

    def rows(model):
        return s.query(model).filter_by(trip_id=ana.trip.id).all()

    ana.log(_priced())
    paid, = rows(TripExpense)
    payer = paid.payer_id
    second, = ben.log(_priced())
    assert second.trip_id == ana.trip.id
    assert len(rows(TripActivity)) == len(rows(TripBudgetItem)) == len(rows(TripExpense)) == 1
    assert rows(TripExpense)[0].payer_id == payer == ana.traveler_id


def test_a_household_member_joins_a_trip_only_when_picked(s):
    """SPEC-16 §4: being in a household opens nothing. Their name on a booking
    puts them on no trip until a reviewer ticks them on it."""
    from app.models import Household, HouseholdMember
    from app.review import service
    from app.review.routes import _passenger_context

    ana, ben = Person(s, "ana", trip=("2031-03-01", "2031-03-20")), Person(s, "ben")
    home = Household(name="Testers")
    s.add(home)
    s.flush()
    members = [HouseholdMember(user_id=p.user.id, household_id=home.id) for p in (ana, ben)]
    s.add_all(members)
    s.commit()
    try:
        named, = ana.log(_flight("ANA9", "301", "YYZ", "LIS", "2031-03-03T21:00",
                                 "2031-03-04T09:30", ben.name))
        assert not scope.can_view_trip(s, ben.user, ana.trip)

        def offered(item):
            pax = _passenger_context(s, item.extraction["payload"], None, item.owner_id, item,
                                     ana.user.id)
            assert pax["unmatched"] == []                    # nobody to create a second time
            ticked = next(i["selected"] for i in pax["identities"]
                          if i["id"] == str(ben.traveler_id))
            assert pax["to_tick"] == ([] if ticked else [ben.name])
            return ticked
        assert offered(named) is False                       # listed, not ticked

        item = ana.capture(_flight("ANB8", "302", "LIS", "YYZ", "2031-03-10T11:00",
                                   "2031-03-10T14:00", ben.name))
        service.apply_edits(s, item, passenger_ids=[str(ben.traveler_id)], strict=True)
        assert offered(item) is True
        mine = scope.capture_edit_filter(ana.user)
        resolve_pending(s, item_filter=mine, clients_for=integrations.ClientCache(s))
        item.review = {**(item.review or {}), "required": False, "action_taken": "approved"}
        s.commit()
        commit_pending(s, dry_run=False, item_filter=mine, clients_for=integrations.ClientCache(s))
        assert item.trip_id == ana.trip.id and scope.can_edit_trip(s, ben.user, ana.trip)
    finally:
        s.rollback()
        for row in (*members, home):
            s.delete(row)
        s.commit()
