"""SPEC-8 §16.2, D-252 (YONDER-406), part 4c: the Trip Map's proposals layer
for editors and the proposed times in the archive export — and that a viewer
gets neither. All names, places and times are invented."""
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

DAY = "2031-05-02"
PIN = {"points": [{"lat": 38.71, "lon": -9.14, "label": "Example square"}]}

if DEPS:
    from app import archive, authn
    from app.config import settings
    from app.db import SessionLocal, engine
    from app.main import app
    from app.models import Base, Trip, TripActivity, TripMember, User
    from app.trips import proposals

    Base.metadata.create_all(engine)
    client = TestClient(app)

    @pytest.fixture()
    def world(monkeypatch):
        monkeypatch.setattr(settings, "auth_required", True)
        tag = uuid.uuid4().hex[:6]
        with SessionLocal() as s:
            users = {n: User(username=f"tpm-{n}-{tag}", auth_source="local")
                     for n in ("owner", "viewer")}
            s.add_all(users.values())
            s.flush()
            trip = Trip(name=f"Tpm trip {tag}", source="manual", owner_id=users["owner"].id,
                        start_date="2031-05-01", end_date="2031-05-04")
            s.add(trip)
            s.flush()
            firm = TripActivity(trip_id=trip.id, type="event", starts_at=f"{DAY}T10:00",
                                values={"name": "Example fair", "when": f"{DAY}T10:00"}, geo=PIN)
            placed = TripActivity(trip_id=trip.id, type="event", starts_at="",
                                  values={"name": "Example tapas crawl"}, geo=PIN)
            loose = TripActivity(trip_id=trip.id, type="event", starts_at="",
                                 values={"name": "Example tile museum"}, geo=PIN)
            s.add_all([firm, placed, loose,
                       TripMember(trip_id=trip.id, user_id=users["viewer"].id)])
            s.flush()
            proposals.propose(firm, f"{DAY}T15:00", by=users["owner"].id)
            proposals.propose(placed, "2031-05-03T13:00", by=users["owner"].id)
            s.commit()
            ids = {"trip": trip.id, "firm": firm.id, "placed": placed.id, "loose": loose.id,
                   **{n: u.id for n, u in users.items()}}
            tokens = {n: authn.issue_access_token(u) for n, u in users.items()}
        yield ids, tokens
        with SessionLocal() as s:
            s.query(TripActivity).filter_by(trip_id=ids["trip"]).delete()
            s.query(TripMember).filter_by(trip_id=ids["trip"]).delete()
            s.query(Trip).filter_by(id=ids["trip"]).delete()
            s.query(User).filter(User.id.in_([ids["owner"], ids["viewer"]])
                                 ).delete(synchronize_session=False)
            s.commit()

    def _h(tokens, who):
        return {"Authorization": f"Bearer {tokens[who]}"}

    def _map(ids, tokens, who):
        r = client.get(f"/api/v1/trips/{ids['trip']}/map", headers=_h(tokens, who))
        assert r.status_code == 200, r.text
        return r.json()

    # ------------------------------------------------------------ the map

    def test_editors_get_the_proposals_layer(world):
        ids, tokens = world
        data = _map(ids, tokens, "owner")
        assert data["proposals"] is True
        feats = {f["id"]: f for f in data["features"]}
        firm = feats[ids["firm"]]
        assert firm["plan_status"] == "firm" and firm["starts_at"] == f"{DAY}T10:00"
        assert firm["proposed_starts_at"] == f"{DAY}T15:00"
        # A proposal with a proposed date is drawn, in the layer, not "no date".
        placed = feats[ids["placed"]]
        assert placed["plan_status"] == "proposed" and placed["starts_at"] is None
        assert placed["proposed_starts_at"] == "2031-05-03T13:00"
        assert ids["placed"] not in {u["id"] for u in data["unplaced"]}
        # An unscheduled one keeps its place in the side panel (owner, 2026-11-25).
        loose = next(u for u in data["unplaced"] if u["id"] == ids["loose"])
        assert loose["no_date"] is True and loose["plan_status"] == "proposed"

    def test_a_viewer_gets_no_proposal_on_the_map(world):
        ids, tokens = world
        data = _map(ids, tokens, "viewer")
        assert data["proposals"] is False
        every = data["features"] + data["unplaced"]
        assert {f["id"] for f in every} == {ids["firm"]}
        f = data["features"][0]
        assert f["starts_at"] == f"{DAY}T10:00"
        assert (f["plan_status"], f["proposed_starts_at"], f["proposed_ends_at"]) == (None, None, None)

    def test_the_proposals_toggle_is_saved_with_the_kinds(world):
        ids, tokens = world
        h = _h(tokens, "owner")
        r = client.put("/api/v1/me/trip-map-filters", json={"hidden": ["proposals", "stays"]},
                       headers=h)
        assert r.status_code == 200 and r.json()["hidden"] == ["stays", "proposals"]
        assert _map(ids, tokens, "owner")["hidden"] == ["stays", "proposals"]
        assert client.put("/api/v1/me/trip-map-filters", json={"hidden": ["ufo"]},
                          headers=h).status_code == 422
        # The web page offers the toggle to editors only, unticked as saved.
        ck = {settings.auth_cookie_name: tokens["owner"]}
        html = client.get(f"/trips/{ids['trip']}", cookies=ck).text
        assert 'data-map-kind="proposals">' in html             # not checked
        client.post("/trips/settings/map-filters", data={"hidden": []}, cookies=ck)
        assert 'data-map-kind="proposals" checked' in client.get(
            f"/trips/{ids['trip']}", cookies=ck).text
        html = client.get(f"/trips/{ids['trip']}",
                          cookies={settings.auth_cookie_name: tokens["viewer"]}).text
        assert 'data-map-kind="proposals"' not in html

    # ------------------------------------------------------------ the archive

    def test_the_owners_export_carries_the_proposals(world):
        ids, _ = world
        with SessionLocal() as s:
            owner, trip = s.get(User, ids["owner"]), s.get(Trip, ids["trip"])
            doc = archive.trip_section(s, owner, trip)
        rows = {r["id"]: r for r in doc["timeline"]}
        firm = rows[ids["firm"]]
        assert firm["plan_status"] == "firm" and firm["starts_at"] == f"{DAY}T10:00"
        assert firm["proposal"]["starts_at"] == f"{DAY}T15:00" and firm["proposal"]["by_me"]
        assert firm["proposal"]["proposed_at"].endswith("Z")
        placed = rows[ids["placed"]]
        assert placed["plan_status"] == "proposed" and placed["starts_at"] is None
        assert placed["proposal"]["starts_at"] == "2031-05-03T13:00"
        assert rows[ids["loose"]]["proposal"] is None

    def test_a_viewers_export_has_no_proposal(world):
        ids, _ = world
        with SessionLocal() as s:
            viewer, trip = s.get(User, ids["viewer"]), s.get(Trip, ids["trip"])
            a = s.get(TripActivity, ids["firm"])
            # A shared trip's file holds only what the person captured; the
            # helper still never labels a proposal for someone who can't see one.
            row = archive._activity(a, archive._People(s, viewer), {}, viewer,
                                    owned=False, sees=False,
                                    origins=archive._Origins(s, viewer))
            doc = archive.trip_section(s, viewer, trip)
        assert row["proposal"] is None and row["plan_status"] == "firm"
        assert all(r["proposal"] is None for r in doc["timeline"])
