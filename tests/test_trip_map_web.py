"""SPEC-8 §17 / D-256 (YONDER-413) — the trip page's Map tab: shown to whoever can
view the trip (a view-only share included), its data at /trips/{id}/map.json under
the same rule, and its toggles saved on your own account. Invented data only."""
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    from fastapi.testclient import TestClient
    DEPS = True
except ImportError:
    DEPS = False

if DEPS:
    from app import authn
    from app.config import settings
    from app.db import SessionLocal, engine
    from app.main import app
    from app.models import Base, Trip, TripActivity, TripMember, User

    Base.metadata.create_all(engine)
    client = TestClient(app)

    def _ck(uid):
        with SessionLocal() as s:
            return {settings.auth_cookie_name: authn.issue_access_token(s.get(User, uid))}

    @pytest.fixture()
    def world(monkeypatch):
        monkeypatch.setattr(settings, "auth_required", True)
        tag = uuid.uuid4().hex[:6]
        with SessionLocal() as s:
            users = {n: User(username=f"tmw-{n}-{tag}", auth_source="local")
                     for n in ("owner", "viewer", "stranger")}
            s.add_all(users.values())
            s.flush()
            trip = Trip(name=f"Tmw trip {tag}", source="manual", owner_id=users["owner"].id,
                        start_date="2031-05-01", end_date="2031-05-04")
            s.add(trip)
            s.flush()
            act = TripActivity(trip_id=trip.id, type="lodging", starts_at="2031-05-01T15:00",
                               values={"name": "Hotel Example"},
                               geo={"points": [{"role": "place", "label": "Hotel Example",
                                                "lat": 40.75, "lon": -73.99,
                                                "source": "photon"}]})
            s.add_all([TripMember(trip_id=trip.id, user_id=users["viewer"].id), act])
            s.commit()
            ids = {"trip": trip.id, "act": act.id, **{n: u.id for n, u in users.items()}}
        yield ids
        with SessionLocal() as s:
            s.query(TripActivity).filter_by(trip_id=ids["trip"]).delete()
            s.query(TripMember).filter_by(trip_id=ids["trip"]).delete()
            s.query(Trip).filter_by(id=ids["trip"]).delete()
            s.query(User).filter(User.id.in_([ids[n] for n in ("owner", "viewer", "stranger")])
                                 ).delete(synchronize_session=False)
            s.commit()

    def test_the_map_tab_is_on_the_page_for_the_owner_and_a_viewer(world):
        for who in ("owner", "viewer"):
            page = client.get(f"/trips/{world['trip']}", cookies=_ck(world[who])).text
            assert 'data-tab="map"' in page and 'id="trip-map"' in page, who
            assert f'id="act-{world["act"]}"' in page          # the map links back here
            assert "trip_map.js" in page and "leaflet.js" in page

    def test_map_data_follows_the_trip_page_view_rule(world):
        url = f"/trips/{world['trip']}/map.json"
        for who in ("owner", "viewer"):
            r = client.get(url, cookies=_ck(world[who]))
            assert r.status_code == 200, who
            assert [f["id"] for f in r.json()["features"]] == [world["act"]]
        assert client.get(url, cookies=_ck(world["stranger"])).status_code == 404

    def test_toggles_are_saved_on_your_own_account(world):
        r = client.post("/trips/settings/map-filters", cookies=_ck(world["viewer"]),
                        data={"hidden": ["travel", "boats"]})
        assert r.status_code == 204
        with SessionLocal() as s:
            assert s.get(User, world["viewer"]).trip_map_hidden == ["travel"]
            assert s.get(User, world["owner"]).trip_map_hidden is None
        page = client.get(f"/trips/{world['trip']}", cookies=_ck(world["viewer"])).text
        box = page.split('data-map-kind="travel"', 1)[1].split(">", 1)[0]
        assert "checked" not in box                             # shown unticked
        client.post("/trips/settings/map-filters", cookies=_ck(world["viewer"]), data={})
        with SessionLocal() as s:
            assert s.get(User, world["viewer"]).trip_map_hidden is None

    def test_no_tile_server_still_draws_the_map(world, monkeypatch):
        monkeypatch.setattr(settings, "map_tile_url", "")
        page = client.get(f"/trips/{world['trip']}", cookies=_ck(world["owner"])).text
        assert 'id="trip-map"' in page and 'data-tiles=""' in page
