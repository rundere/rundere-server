"""SPEC-8 §16.3 / §16.5, D-253 (YONDER-406), part 2: moving, locking and
unlocking proposals, the drop rules, the API's proposal fields and who may do
any of it. Part 1's data and visibility tests are in test_timeline_proposals.py.
All names, places and times here are invented."""
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.trips import proposals  # noqa: E402

try:
    from fastapi.testclient import TestClient
    DEPS = True
except ImportError:
    DEPS = False

DAY = "2031-05-02"


def _a(type_="event", starts_at="", proposed_start=None, **values):
    return NS(type=type_, starts_at=starts_at, values=values, proposed_start=proposed_start,
              proposed_end=None, proposed_by=None, proposed_at=None)


# --------------------------------------------------------------- the drop rules

def test_a_drop_onto_an_empty_day_lands_at_the_day_start():
    assert proposals.place(DAY) == f"{DAY}T08:00"
    assert proposals.place(DAY, day_start="07:30") == f"{DAY}T07:30"


def test_a_drop_lands_an_hour_after_or_before_its_neighbour():
    n = _a(starts_at=f"{DAY}T10:00")
    assert proposals.place(DAY, after=n) == f"{DAY}T11:00"
    assert proposals.place(DAY, before=n) == f"{DAY}T09:00"
    # An editor sees the neighbour at its proposed slot, so the drop follows that.
    moved = _a(starts_at=f"{DAY}T10:00", proposed_start=f"{DAY}T16:00")
    assert proposals.place(DAY, after=moved) == f"{DAY}T17:00"


def test_a_drop_stays_within_the_day():
    assert proposals.place(DAY, after=_a(starts_at=f"{DAY}T23:30")) == f"{DAY}T23:59"
    assert proposals.place(DAY, before=_a(starts_at=f"{DAY}T00:30")) == f"{DAY}T00:00"
    # A neighbour on another day (or date-only) counts as the day start.
    assert proposals.place(DAY, after=_a(starts_at="2031-05-03T10:00")) == f"{DAY}T09:00"
    with pytest.raises(ValueError):
        proposals.place("bad")


# --------------------------------------------------------------- the steps

def test_propose_keeps_the_duration_and_never_touches_firm_times():
    a = _a(starts_at=f"{DAY}T19:00", when=f"{DAY}T19:00", endWhen=f"{DAY}T21:00")
    proposals.propose(a, "2031-05-03T14:00", by="u1")
    assert (a.proposed_start, a.proposed_end, a.proposed_by) == (
        "2031-05-03T14:00", "2031-05-03T16:00", "u1")
    assert a.values == {"when": f"{DAY}T19:00", "endWhen": f"{DAY}T21:00"}
    assert a.starts_at == f"{DAY}T19:00"
    with pytest.raises(proposals.NotAllowed):
        proposals.propose(_a("note"), f"{DAY}T10:00", by="u1")
    with pytest.raises(ValueError):
        proposals.propose(_a(), "nonsense", by="u1")


def test_lock_makes_the_proposal_firm():
    a = _a(starts_at=f"{DAY}T19:00", when=f"{DAY}T19:00", endWhen=f"{DAY}T21:00")
    proposals.propose(a, "2031-05-03T14:00", by="u1")
    proposals.lock(a)
    assert a.values == {"when": "2031-05-03T14:00", "endWhen": "2031-05-03T16:00"}
    assert a.starts_at == "2031-05-03T14:00" and a.proposed_start is None
    with pytest.raises(proposals.NotAllowed):
        proposals.lock(a)                       # nothing left to lock


def test_unlock_moves_firm_to_proposed_and_back_exactly():
    a = _a(starts_at=f"{DAY}T10:00", when=f"{DAY}T10:00", endWhen=f"{DAY}T12:00", name="x")
    proposals.unlock(a, by="u1")
    assert (a.proposed_start, a.proposed_end) == (f"{DAY}T10:00", f"{DAY}T12:00")
    assert a.values == {"name": "x"} and a.starts_at == ""
    assert proposals.is_pure_proposal(a) and not proposals.counts(a)
    with pytest.raises(proposals.NotAllowed):
        proposals.unlock(a, by="u1")
    # A date-only booking stays date-only, so a lock restores it as it was.
    d = _a(starts_at=DAY, when=DAY)
    proposals.unlock(d, by="u1")
    assert d.proposed_start == DAY
    proposals.lock(d)
    assert d.values == {"when": DAY} and d.starts_at == DAY


def test_withdraw_discards_or_unschedules_but_never_drops_a_booking():
    firm = _a(starts_at=f"{DAY}T10:00", when=f"{DAY}T10:00")
    proposals.propose(firm, f"{DAY}T15:00", by="u1")
    assert proposals.withdraw(firm) == "discarded"
    assert firm.starts_at == f"{DAY}T10:00" and firm.proposed_start is None
    pure = _a(proposed_start=f"{DAY}T15:00")
    assert proposals.withdraw(pure) == "unscheduled" and pure.proposed_start is None
    shortcut = _a(starts_at=f"{DAY}T10:00", when=f"{DAY}T10:00")
    assert proposals.withdraw(shortcut, unlock_first=True) == "unscheduled"
    assert shortcut.starts_at == "" and shortcut.proposed_start is None
    assert "when" not in shortcut.values


if DEPS:
    from app import authn, demo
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
            users = {n: User(username=f"tpa-{n}-{tag}", auth_source="local")
                     for n in ("owner", "viewer", "stranger")}
            s.add_all(users.values())
            s.flush()
            trips = [Trip(name=f"Tpa trip {tag} {i}", source="manual",
                          owner_id=users["owner"].id, start_date="2031-05-01",
                          end_date="2031-05-04") for i in (1, 2)]
            s.add_all(trips)
            s.flush()
            trip, other = trips
            acts = {
                "firm": TripActivity(trip_id=trip.id, type="event", starts_at=f"{DAY}T10:00",
                                     values={"name": "Example fair", "when": f"{DAY}T10:00"}),
                "late": TripActivity(trip_id=trip.id, type="event", starts_at=f"{DAY}T19:00",
                                     values={"name": "Example concert", "when": f"{DAY}T19:00",
                                             "endWhen": f"{DAY}T21:00"}),
                "proposal": TripActivity(trip_id=trip.id, type="event", starts_at="",
                                         values={"name": "Example proposal dinner"}),
                "note": TripActivity(trip_id=trip.id, type="note", starts_at="",
                                     values={"title": "Example packing note"}),
                "hotel": TripActivity(trip_id=trip.id, type="lodging", starts_at="2031-05-01",
                                      values={"name": "Example Hotel", "when": "2031-05-01",
                                              "endWhen": "2031-05-04"}),
                "elsewhere": TripActivity(trip_id=other.id, type="event",
                                          starts_at=f"{DAY}T13:00",
                                          values={"name": "Example other trip",
                                                  "when": f"{DAY}T13:00"}),
            }
            s.add_all([TripMember(trip_id=trip.id, user_id=users["viewer"].id),
                       *acts.values()])
            s.commit()
            ids = {"trip": trip.id, "other": other.id,
                   **{n: u.id for n, u in users.items()},
                   **{k: a.id for k, a in acts.items()}}
            tokens = {n: authn.issue_access_token(u) for n, u in users.items()}
        yield ids, tokens
        with SessionLocal() as s:
            for tid in (ids["trip"], ids["other"]):
                s.query(TripActivity).filter_by(trip_id=tid).delete()
                s.query(TripMember).filter_by(trip_id=tid).delete()
                s.query(Trip).filter_by(id=tid).delete()
            s.query(User).filter(User.id.in_([ids[n] for n in ("owner", "viewer", "stranger")])
                                 ).delete(synchronize_session=False)
            s.commit()

    def _h(tokens, who):
        return {"Authorization": f"Bearer {tokens[who]}"}

    def _base(ids, key):
        return f"/api/v1/trips/{ids['trip']}/activities/{ids[key]}"

    def _row(aid):
        with SessionLocal() as s:
            a = s.get(TripActivity, aid)
            s.expunge(a)
            return a

    def test_moving_a_firm_item_writes_only_a_proposal(world):
        ids, tokens = world
        r = client.put(f"{_base(ids, 'late')}/proposal", json={"start": "2031-05-03T14:00"},
                       headers=_h(tokens, "owner"))
        assert r.status_code == 200, r.text
        body = r.json()
        assert (body["proposed_starts_at"], body["proposed_ends_at"]) == (
            "2031-05-03T14:00", "2031-05-03T16:00")
        assert body["plan_status"] == "firm" and body["starts_at"] == f"{DAY}T19:00"
        row = _row(ids["late"])
        assert row.values["when"] == f"{DAY}T19:00" and row.proposed_by == ids["owner"]

    def test_a_placement_follows_the_drop_rules_and_the_day_start(world):
        ids, tokens = world
        url, h = f"{_base(ids, 'proposal')}/proposal", _h(tokens, "owner")
        r = client.put(url, json={"day": DAY, "after_id": ids["firm"]}, headers=h)
        assert r.json()["proposed_starts_at"] == f"{DAY}T11:00"
        r = client.put(url, json={"day": "2031-05-04"}, headers=h)
        assert r.json()["proposed_starts_at"] == "2031-05-04T08:00"
        r = client.patch("/api/v1/auth/me", json={"day_start_time": "07:00"}, headers=h)
        assert r.status_code == 200 and r.json()["day_start_time"] == "07:00"
        assert client.get("/api/v1/auth/me", headers=h).json()["day_start_time"] == "07:00"
        r = client.put(url, json={"day": "2031-05-04"}, headers=h)
        assert r.json()["proposed_starts_at"] == "2031-05-04T07:00"
        assert client.patch("/api/v1/auth/me", json={"day_start_time": "25:00"},
                            headers=h).status_code == 422

    def test_a_neighbour_from_another_trip_is_refused(world):
        ids, tokens = world
        r = client.put(f"{_base(ids, 'proposal')}/proposal",
                       json={"day": DAY, "after_id": ids["elsewhere"]},
                       headers=_h(tokens, "owner"))
        assert r.status_code == 400
        assert _row(ids["proposal"]).proposed_start is None

    def test_a_note_refuses_every_step(world):
        ids, tokens = world
        url, h = _base(ids, "note"), _h(tokens, "owner")
        assert client.put(f"{url}/proposal", json={"start": f"{DAY}T09:00"},
                          headers=h).status_code == 409
        assert client.post(f"{url}/unlock", headers=h).status_code == 409
        assert client.delete(f"{url}/proposal", headers=h).status_code == 409
        assert _row(ids["note"]).proposed_start is None

    def test_lock_one_item(world):
        ids, tokens = world
        url, h = _base(ids, "late"), _h(tokens, "owner")
        client.put(f"{url}/proposal", json={"start": "2031-05-03T14:00"}, headers=h)
        r = client.post(f"{url}/lock", headers=h)
        assert r.status_code == 200 and r.json()["starts_at"] == "2031-05-03T14:00"
        row = _row(ids["late"])
        assert row.values["when"] == "2031-05-03T14:00" and row.proposed_start is None
        assert client.post(f"{url}/lock", headers=h).status_code == 409

    def test_unlock_then_unschedule(world):
        ids, tokens = world
        url, h = _base(ids, "firm"), _h(tokens, "owner")
        body = client.post(f"{url}/unlock", headers=h).json()
        assert body["plan_status"] == "proposed" and body["counts"] is False
        assert body["proposed_starts_at"] == f"{DAY}T10:00" and body["starts_at"] is None
        body = client.delete(f"{url}/proposal", headers=h).json()
        assert body["outcome"] == "unscheduled" and body["proposed_starts_at"] is None
        row = _row(ids["firm"])                              # the item itself survives
        assert row.values["name"] == "Example fair" and row.starts_at == ""

    def test_the_unlock_and_unschedule_shortcut(world):
        ids, tokens = world
        r = client.delete(f"{_base(ids, 'late')}/proposal?unlock=true",
                          headers=_h(tokens, "owner"))
        assert r.json()["outcome"] == "unscheduled"
        row = _row(ids["late"])
        assert row.starts_at == "" and "when" not in row.values and row.proposed_start is None

    def test_lock_all_and_lock_some(world):
        ids, tokens = world
        h = _h(tokens, "owner")
        client.put(f"{_base(ids, 'late')}/proposal", json={"start": "2031-05-03T14:00"},
                   headers=h)
        client.put(f"{_base(ids, 'proposal')}/proposal", json={"start": "2031-05-03T20:00"},
                   headers=h)
        lock_url = f"/api/v1/trips/{ids['trip']}/lock"
        # Only ids on this trip with something proposed are locked.
        r = client.post(lock_url, json={"ids": [ids["late"], ids["elsewhere"]]}, headers=h)
        assert r.json() == {"locked": 1, "ids": [ids["late"]]}
        r = client.post(lock_url, headers=h).json()
        # The pure proposal, and the hotel's seeded 3 PM / 11 AM times.
        assert r["locked"] == 2 and set(r["ids"]) == {ids["proposal"], ids["hotel"]}
        assert _row(ids["proposal"]).starts_at == "2031-05-03T20:00"
        assert _row(ids["hotel"]).values["when"] == "2031-05-01T15:00"

    def test_only_editors_may_move_or_lock(world, monkeypatch):
        ids, tokens = world
        calls = [
            ("put", f"{_base(ids, 'firm')}/proposal", {"start": f"{DAY}T15:00"}),
            ("delete", f"{_base(ids, 'hotel')}/proposal", None),
            ("post", f"{_base(ids, 'firm')}/unlock", None),
            ("post", f"{_base(ids, 'hotel')}/lock", None),
            ("post", f"/api/v1/trips/{ids['trip']}/lock", None),
        ]
        for who, code in (("viewer", 403), ("stranger", 404)):
            for method, url, body in calls:
                kw = {"json": body} if body else {}
                r = getattr(client, method)(url, headers=_h(tokens, who), **kw)
                assert r.status_code == code, (who, method, url)
        firm, hotel = _row(ids["firm"]), _row(ids["hotel"])
        assert firm.starts_at == f"{DAY}T10:00" and firm.proposed_start is None
        assert hotel.proposed_start == "2031-05-01T15:00"      # still seeded, not locked
        monkeypatch.setattr(demo, "read_only", lambda: True)
        r = client.put(calls[0][1], json=calls[0][2], headers=_h(tokens, "owner"))
        assert r.status_code == 403

    def test_a_viewer_sees_no_proposal_fields(world):
        ids, tokens = world
        client.put(f"{_base(ids, 'firm')}/proposal", json={"start": f"{DAY}T15:00"},
                   headers=_h(tokens, "owner"))
        url = f"/api/v1/trips/{ids['trip']}"

        def firm_as(who):
            acts = client.get(url, headers=_h(tokens, who)).json()["activities"]
            return next(a for a in acts if a["id"] == ids["firm"])
        mine = firm_as("owner")
        assert mine["proposed_starts_at"] == f"{DAY}T15:00" and mine["plan_status"] == "firm"
        assert mine["proposed_by"] and mine["counts"] is True
        theirs = firm_as("viewer")
        assert theirs["starts_at"] == f"{DAY}T10:00"
        assert {k: theirs[k] for k in ("proposed_starts_at", "proposed_ends_at",
                                       "proposed_by", "plan_status", "counts")} == dict.fromkeys(
            ("proposed_starts_at", "proposed_ends_at", "proposed_by", "plan_status", "counts"))

    def test_propose_true_on_create_and_patch_leaves_firm_times_alone(world):
        ids, tokens = world
        h = _h(tokens, "owner")
        r = client.post(f"/api/v1/trips/{ids['trip']}/activities", headers=h, json={
            "type": "event", "propose": True,
            "values": {"name": "Example agent pick", "when": "2031-05-03T12:00"}})
        assert r.status_code == 201, r.text
        body = r.json()
        assert not body["starts_at"] and "when" not in body["values"]
        assert body["proposed_starts_at"] == "2031-05-03T12:00"
        assert body["plan_status"] == "proposed" and body["counts"] is False
        r = client.patch(_base(ids, "firm"), headers=h, json={
            "values": {"name": "Example fair", "when": f"{DAY}T15:00"}, "propose": True})
        body = r.json()
        assert body["starts_at"] == f"{DAY}T10:00" and body["values"]["when"] == f"{DAY}T10:00"
        assert body["proposed_starts_at"] == f"{DAY}T15:00"
        # Without the flag a write is firm, as older builds expect.
        r = client.patch(_base(ids, "firm"), headers=h, json={"starts_at": f"{DAY}T11:00"})
        assert r.json()["starts_at"] == f"{DAY}T11:00"

    def test_the_capability_is_advertised():
        caps = client.get("/api/v1/auth/methods").json()["capabilities"]
        assert "timeline_proposals" in caps
