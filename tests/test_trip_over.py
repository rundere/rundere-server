"""YONDER-420 / D-255 — a trip is over once its last day's timeline is done.

The reported case: a trip ending today whose return flight has already landed
still showed under IN PROGRESS until midnight, because the status read the
trip's dates only. Now the last day's items decide; with none, the dates do."""
import sys
import uuid
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.trips.nextup import date_status, last_day_over  # noqa: E402

try:
    from fastapi.testclient import TestClient
    DEPS = True
except ImportError:
    DEPS = False

LAST = "2031-11-29"


def _a(type_, when, end=None):
    v = {"when": when}
    if end:
        v["endWhen"] = end
    return NS(id=f"{type_}-{when}", type=type_, starts_at=when, values=v, trip_id="t")


HOTEL = _a("lodging", "2031-11-28T15:00", "2031-11-29T11:00")
FLIGHT_HOME = _a("flight", "2031-11-29T16:30", "2031-11-29T17:57")


def test_after_the_last_flight_lands_the_trip_is_over():
    assert last_day_over([HOTEL, FLIGHT_HOME], LAST, f"{LAST}T17:57") is True
    assert last_day_over([HOTEL, FLIGHT_HOME], LAST, f"{LAST}T20:00") is True


def test_while_anything_on_the_last_day_is_ahead_or_under_way_it_is_not():
    assert last_day_over([HOTEL, FLIGHT_HOME], LAST, f"{LAST}T09:00") is False
    assert last_day_over([HOTEL, FLIGHT_HOME], LAST, f"{LAST}T17:00") is False   # in the air


def test_an_item_with_no_end_is_done_once_it_starts():
    assert last_day_over([_a("flight", f"{LAST}T08:00")], LAST, f"{LAST}T08:30") is True


def test_a_stay_checked_out_of_on_the_last_day_counts():
    """The check-out (the end) is what touches the last day, not the check-in."""
    assert last_day_over([HOTEL], LAST, f"{LAST}T12:00") is True


def test_a_date_only_item_on_the_last_day_runs_to_the_end_of_the_day():
    assert last_day_over([_a("event", LAST)], LAST, f"{LAST}T20:00") is False


def test_nothing_on_the_last_day_leaves_it_to_the_dates():
    earlier = _a("flight", "2031-11-27T10:00", "2031-11-27T12:00")
    assert last_day_over([earlier], LAST, f"{LAST}T20:00") is None
    assert last_day_over([], LAST, f"{LAST}T20:00") is None


def test_notes_and_undated_items_never_count():
    note = _a("note", f"{LAST}T23:00")
    undated = NS(id="u", type="event", starts_at=None, values={}, trip_id="t")
    assert last_day_over([note, undated], LAST, f"{LAST}T20:00") is None
    assert last_day_over([FLIGHT_HOME, note], LAST, f"{LAST}T20:00") is True


def test_the_date_rule_is_unchanged():
    t = NS(start_date="2031-11-20", end_date=LAST)
    assert date_status(t, "2031-11-19") == "upcoming"
    assert date_status(t, LAST) == "inprogress"
    assert date_status(t, "2031-11-30") == "past"


def test_ended_today_reads_as_such():
    from app.trips.routes import trip_when
    t = NS(start_date="2031-11-20", end_date=LAST)
    assert trip_when(t, LAST, "past") == "ended today"
    assert trip_when(t, LAST) == "In progress"                     # dates alone


if DEPS:
    from app import authn, clock
    from app.config import settings
    from app.db import SessionLocal, engine
    from app.main import app
    from app.models import (Base, TravelerIdentity, Trip, TripActivity,
                            TripActivityTraveler, TripTraveler, User)

    Base.metadata.create_all(engine)
    client = TestClient(app)

    def _person(s, tag, name):
        t = TravelerIdentity(display_name=f"To {name} {tag}", kind="guest")
        s.add(t)
        s.flush()
        u = User(username=f"to-{name.lower()}-{tag}", auth_source="local", traveler_id=t.id)
        s.add(u)
        s.flush()
        return u

    @pytest.fixture()
    def world(monkeypatch):
        """Ada's trip ends today (2031-11-29): her flight home lands 17:57. Her
        partner Ben is on the trip too, with a later flight of his own. A second
        trip of Ada's starts next month."""
        monkeypatch.setattr(settings, "auth_required", True)
        tag = uuid.uuid4().hex[:6]
        with SessionLocal() as s:
            ada, ben = _person(s, tag, "Ada"), _person(s, tag, "Ben")
            trip = Trip(name=f"To Lisbon {tag}", source="manual", owner_id=ada.id,
                        start_date="2031-11-20", end_date=LAST)
            nxt = Trip(name=f"To Oslo {tag}", source="manual", owner_id=ada.id,
                       start_date="2031-12-10", end_date="2031-12-14")
            s.add_all([trip, nxt])
            s.flush()
            for t in (trip, nxt):
                s.add_all([TripTraveler(trip_id=t.id, traveler_id=ada.traveler_id),
                           TripTraveler(trip_id=t.id, traveler_id=ben.traveler_id)])
            hers = TripActivity(trip_id=trip.id, type="flight", starts_at=f"{LAST}T16:30",
                                values={"when": f"{LAST}T16:30", "endWhen": f"{LAST}T17:57",
                                        "from": "LIS", "to": "LHR"})
            his = TripActivity(trip_id=trip.id, type="flight", starts_at=f"{LAST}T21:00",
                               values={"when": f"{LAST}T21:00", "endWhen": f"{LAST}T23:00",
                                       "from": "LIS", "to": "AMS"})
            s.add_all([hers, his])
            s.flush()
            s.add_all([TripActivityTraveler(activity_id=hers.id, traveler_id=ada.traveler_id),
                       TripActivityTraveler(activity_id=his.id, traveler_id=ben.traveler_id)])
            s.commit()
            ids = dict(ada=ada.id, ben=ben.id, trip=trip.id, nxt=nxt.id,
                       acts=[hers.id, his.id], tvs=[ada.traveler_id, ben.traveler_id])
            people = {k: s.get(User, ids[k]) for k in ("ada", "ben")}
            for u in people.values():
                s.expunge(u)
        yield people, ids
        with SessionLocal() as s:
            s.query(TripActivityTraveler).filter(
                TripActivityTraveler.activity_id.in_(ids["acts"])).delete(synchronize_session=False)
            s.query(TripActivity).filter(TripActivity.id.in_(ids["acts"])).delete(synchronize_session=False)
            for tid in (ids["trip"], ids["nxt"]):
                s.query(TripTraveler).filter_by(trip_id=tid).delete()
                s.query(Trip).filter(Trip.id == tid).delete()
            s.query(User).filter(User.id.in_([ids["ada"], ids["ben"]])).delete(synchronize_session=False)
            s.query(TravelerIdentity).filter(
                TravelerIdentity.id.in_(ids["tvs"])).delete(synchronize_session=False)
            s.commit()

    def _at(monkeypatch, hh, mm):
        monkeypatch.setattr(clock, "now_for",
                            lambda session, user, **k: datetime(2031, 11, 29, hh, mm))

    def _ck(u):
        return {settings.auth_cookie_name: authn.issue_access_token(u)}

    def _bearer(u):
        return {"Authorization": f"Bearer {authn.issue_access_token(u)}"}

    def test_trips_statuses_follow_each_viewers_own_timeline(world):
        from app.trips.nextup import trip_statuses
        people, ids = world
        with SessionLocal() as s:
            trips = s.query(Trip).filter(Trip.id.in_([ids["trip"], ids["nxt"]])).all()
            ada = trip_statuses(s, trips, f"{LAST}T18:00", people["ada"])
            ben = trip_statuses(s, trips, f"{LAST}T18:00", people["ben"])
            early = trip_statuses(s, trips, f"{LAST}T09:00", people["ada"])
        assert ada[ids["trip"]] == "past" and ada[ids["nxt"]] == "upcoming"
        assert ben[ids["trip"]] == "inprogress"          # his flight is still ahead
        assert early[ids["trip"]] == "inprogress"

    def test_trips_list_moves_the_trip_to_past_once_home(world, monkeypatch):
        people, ids = world
        _at(monkeypatch, 18, 0)
        up = client.get("/trips", cookies=_ck(people["ada"])).text
        assert "To Oslo" in up and "To Lisbon" not in up
        past = client.get("/trips?status=past", cookies=_ck(people["ada"])).text
        assert "To Lisbon" in past and "ended today" in past
        _at(monkeypatch, 9, 0)
        up = client.get("/trips", cookies=_ck(people["ada"])).text
        assert "To Lisbon" in up and "In progress" in up

    def test_home_and_the_api_move_on_to_the_next_trip(world, monkeypatch):
        people, ids = world
        _at(monkeypatch, 18, 0)
        api = client.get("/api/v1/dashboard", headers=_bearer(people["ada"])).json()
        assert api["next_trip"]["id"] == ids["nxt"] and not api["next_trip"]["in_progress"]
        ben = client.get("/api/v1/dashboard", headers=_bearer(people["ben"])).json()
        assert ben["next_trip"]["id"] == ids["trip"] and ben["next_trip"]["in_progress"]
        home = client.get("/", cookies=_ck(people["ada"])).text
        assert "TRIP IN PROGRESS" not in home
