"""SPEC-8 §17 / D-256 (YONDER-413) — the trip map's data: flights as arcs, travel as
lines, places as pins, from the pins already stored; a side panel for what has no
date or no pin; one filter per kind, saved per person; visible to whoever can view
the trip. All places, codes and names here are invented."""
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.trips import trip_map  # noqa: E402

try:
    from fastapi.testclient import TestClient
    DEPS = True
except ImportError:
    DEPS = False


def _pt(role, lat, lon, label=""):
    return {"role": role, "label": label, "lat": lat, "lon": lon, "source": "photon"}


def _a(type_, when, *points, aid=None, route=None, **values):
    geo = {"points": list(points)} if points else None
    if geo and route:
        geo["route"] = {"polyline": route}
    return NS(id=aid or f"{type_}-{when}", type=type_, starts_at=when,
              values={"when": when, **values}, geo=geo, trip_id="t")


FLIGHT = _a("flight", "2031-05-01T09:00", _pt("from", 51.47, -0.45, "AAA"),
            _pt("to", 40.64, -73.78, "BBB"), aid="f1")
HOTEL = _a("lodging", "2031-05-01T15:00", _pt("place", 40.75, -73.99, "Hotel Example"),
           aid="h1", name="Hotel Example")
DINNER = _a("dining", "2031-05-01T19:00", _pt("place", 40.73, -74.0), aid="d1",
            name="Cafe Test")
TRAIN = _a("train", "2031-05-02T08:00", _pt("from", 40.75, -73.99), _pt("to", 42.65, -73.75),
           aid="t1")
NOTE = _a("note", "2031-05-01T08:00", aid="n1", text="Pack the adapter")
UNPINNED = _a("event", "2031-05-03T10:00", aid="e1", name="Somewhere unknown")
UNDATED = _a("tour", None, _pt("place", 40.7, -74.0), aid="u1", name="Harbour tour")


def _by_id(out):
    return {f["id"]: f for f in out["features"]}


def test_kinds_cover_every_locatable_type_exactly_once():
    from app.trips import geo
    owned = [t for _, _, types in trip_map.KINDS for t in types]
    assert len(owned) == len(set(owned))
    assert {t for t, spec in geo._POINTS.items() if spec} == set(owned)


def test_flights_are_arcs_with_a_pin_at_each_airport():
    f = _by_id(trip_map.build([FLIGHT]))["f1"]
    assert f["kind"] == "flights" and not f["line"]["dashed"]
    assert len(f["line"]["points"]) > 2                       # an arc, not a chord
    assert [p["label"] for p in f["pins"]] == ["AAA", "BBB"]


def test_an_arc_over_the_date_line_stays_continuous():
    pacific = _a("flight", "2031-06-01T10:00", _pt("from", 35.5, 139.8, "CCC"),
                 _pt("to", 37.6, -122.4, "DDD"), aid="p1")
    line = _by_id(trip_map.build([pacific]))["p1"]["line"]["points"]
    assert all(abs(b[1] - a[1]) < 180 for a, b in zip(line, line[1:]))


def test_places_are_one_pin_and_travel_a_dashed_line():
    out = _by_id(trip_map.build([HOTEL, DINNER, TRAIN]))
    assert out["h1"]["line"] is None and len(out["h1"]["pins"]) == 1
    assert out["h1"]["kind"] == "stays" and out["d1"]["kind"] == "activities"
    assert out["t1"]["kind"] == "travel" and out["t1"]["line"]["dashed"]


def test_a_road_trip_follows_its_stored_route():
    from resolve.routing import encode_polyline
    road = [(40.75, -73.99), (41.0, -73.9), (41.5, -73.8)]
    drive = _a("drive", "2031-05-02T09:00", _pt("from", *road[0]), _pt("to", *road[-1]),
               aid="r1", route=encode_polyline(road, 6))
    line = _by_id(trip_map.build([drive]))["r1"]["line"]
    assert not line["dashed"] and len(line["points"]) == 3


def test_side_panel_lists_no_date_and_no_pin_once_and_never_notes():
    out = trip_map.build([HOTEL, NOTE, UNPINNED, UNDATED])
    panel = {u["id"]: u for u in out["unplaced"]}
    assert set(panel) == {"e1", "u1"}
    assert panel["e1"]["no_pin"] and not panel["e1"]["no_date"]
    assert panel["u1"]["no_date"] and not panel["u1"]["no_pin"]
    assert "u1" in _by_id(out) and "n1" not in _by_id(out)   # undated but pinned: drawn too


def test_half_located_travel_is_its_one_pin_and_not_listed():
    half = _a("train", "2031-05-04T08:00", _pt("from", 40.75, -73.99), aid="x1")
    out = trip_map.build([half])
    assert _by_id(out)["x1"]["line"] is None and out["unplaced"] == []


def test_hidden_keeps_only_known_kinds_in_toggle_order():
    assert trip_map.clean_hidden(["travel", "bogus", "flights"]) == ["flights", "travel"]
    assert trip_map.clean_hidden(None) == [] and trip_map.clean_hidden("flights") == []


if DEPS:
    from app import authn
    from app.config import settings
    from app.db import SessionLocal, engine
    from app.main import app
    from app.models import Base, Trip, TripActivity, TripMember, User

    Base.metadata.create_all(engine)
    client = TestClient(app)

    @pytest.fixture()
    def world(monkeypatch):
        monkeypatch.setattr(settings, "auth_required", True)
        tag = uuid.uuid4().hex[:6]
        with SessionLocal() as s:
            users = {n: User(username=f"tm-{n}-{tag}", auth_source="local")
                     for n in ("owner", "viewer", "stranger")}
            s.add_all(users.values())
            s.flush()
            trip = Trip(name=f"Tm trip {tag}", source="manual", owner_id=users["owner"].id,
                        start_date="2031-05-01", end_date="2031-05-04")
            s.add(trip)
            s.flush()
            s.add_all([TripMember(trip_id=trip.id, user_id=users["viewer"].id),
                       TripActivity(trip_id=trip.id, type="flight",
                                    starts_at="2031-05-01T09:00",
                                    values={"from": "AAA", "to": "BBB"},
                                    geo={"points": [_pt("from", 51.47, -0.45, "AAA"),
                                                    _pt("to", 40.64, -73.78, "BBB")]}),
                       TripActivity(trip_id=trip.id, type="event", starts_at=None,
                                    values={"name": "Example fair"})])
            s.commit()
            ids = {"trip": trip.id, **{n: u.id for n, u in users.items()}}
            heads = {n: {"Authorization": f"Bearer {authn.issue_access_token(u)}"}
                     for n, u in users.items()}
        yield ids, heads
        with SessionLocal() as s:
            s.query(TripActivity).filter_by(trip_id=ids["trip"]).delete()
            s.query(TripMember).filter_by(trip_id=ids["trip"]).delete()
            s.query(Trip).filter_by(id=ids["trip"]).delete()
            s.query(User).filter(User.id.in_([ids[n] for n in ("owner", "viewer", "stranger")])
                                 ).delete(synchronize_session=False)
            s.commit()

    def test_owner_and_view_only_share_read_the_map_a_stranger_gets_404(world):
        ids, heads = world
        url = f"/api/v1/trips/{ids['trip']}/map"
        for who in ("owner", "viewer"):
            r = client.get(url, headers=heads[who])
            assert r.status_code == 200, who
            body = r.json()
            assert [k["key"] for k in body["kinds"]] == ["flights", "stays", "activities",
                                                         "travel"]
            assert [f["type"] for f in body["features"]] == ["flight"]
            # The undated event is a pure proposal (D-252): the owner sees it
            # in the side panel; a view-only share never sees it.
            assert [(u["type"], u["no_date"], u["no_pin"]) for u in body["unplaced"]] == (
                [("event", True, True)] if who == "owner" else [])
        assert client.get(url, headers=heads["stranger"]).status_code == 404
        assert client.get(url).status_code == 401

    def test_filters_are_saved_per_person_and_validated(world):
        ids, heads = world
        r = client.put("/api/v1/me/trip-map-filters", headers=heads["viewer"],
                       json={"hidden": ["travel", "flights", "flights"]})
        assert r.status_code == 200 and r.json() == {"hidden": ["flights", "travel"]}
        url = f"/api/v1/trips/{ids['trip']}/map"
        assert client.get(url, headers=heads["viewer"]).json()["hidden"] == ["flights", "travel"]
        assert client.get(url, headers=heads["owner"]).json()["hidden"] == []   # own only
        bad = client.put("/api/v1/me/trip-map-filters", headers=heads["viewer"],
                         json={"hidden": ["boats"]})
        assert bad.status_code == 422
        client.put("/api/v1/me/trip-map-filters", headers=heads["viewer"], json={"hidden": []})
        with SessionLocal() as s:
            assert s.get(User, ids["viewer"]).trip_map_hidden is None
