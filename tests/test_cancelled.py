"""SPEC-8 §19, D-268/D-269 (YONDER-435/436): cancelling a timeline item and a
whole trip by hand — kept, marked, left out of planning, restorable, with the
person's own reason. All names, places and dates are invented."""
import sys
import uuid
from datetime import datetime, timezone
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

if DEPS:
    from app import authn
    from app.config import settings
    from app.db import SessionLocal, engine
    from app.main import app
    from app.models import (Base, Trip, TripActivity, TripBudgetItem, TripMember, TripTraveler,
                            TravelerIdentity, User)

    Base.metadata.create_all(engine)
    client = TestClient(app)

    @pytest.fixture()
    def world(monkeypatch):
        monkeypatch.setattr(settings, "auth_required", True)
        tag = uuid.uuid4().hex[:6]
        with SessionLocal() as s:
            trav = TravelerIdentity(display_name=f"cx-trav-{tag}", kind="companion")
            s.add(trav)
            s.flush()
            users = {n: User(username=f"cx-{n}-{tag}", auth_source="local")
                     for n in ("owner", "viewer", "stranger")}
            users["traveller"] = User(username=f"cx-traveller-{tag}", auth_source="local",
                                      traveler_id=trav.id)
            s.add_all(users.values())
            s.flush()
            trip = Trip(name=f"Cx trip {tag}", source="manual", owner_id=users["owner"].id,
                        start_date="2031-05-01", end_date="2031-05-04")
            s.add(trip)
            s.flush()
            acts = {
                "flight": TripActivity(trip_id=trip.id, type="flight", starts_at=f"{DAY}T10:00",
                                       values={"from": "AAA", "to": "BBB",
                                               "when": f"{DAY}T10:00"}),
                "dinner": TripActivity(trip_id=trip.id, type="event", starts_at=f"{DAY}T19:00",
                                       values={"name": "Example dinner",
                                               "when": f"{DAY}T19:00"}),
                "note": TripActivity(trip_id=trip.id, type="note", starts_at="",
                                     values={"title": "Example note"}),
            }
            s.add_all([TripMember(trip_id=trip.id, user_id=users["viewer"].id),
                       TripTraveler(trip_id=trip.id, traveler_id=trav.id), *acts.values()])
            s.commit()
            ids = {"trip": trip.id, "trav": trav.id,
                   **{n: u.id for n, u in users.items()},
                   **{k: a.id for k, a in acts.items()}}
            tokens = {n: authn.issue_access_token(u) for n, u in users.items()}
        yield ids, tokens
        with SessionLocal() as s:
            s.query(TripBudgetItem).filter_by(trip_id=ids["trip"]).delete()
            s.query(TripActivity).filter_by(trip_id=ids["trip"]).delete()
            s.query(TripMember).filter_by(trip_id=ids["trip"]).delete()
            s.query(TripTraveler).filter_by(trip_id=ids["trip"]).delete()
            s.query(Trip).filter_by(id=ids["trip"]).delete()
            s.query(User).filter(User.id.in_([ids[n] for n in
                                              ("owner", "viewer", "stranger", "traveller")])
                                 ).delete(synchronize_session=False)
            s.query(TravelerIdentity).filter_by(id=ids["trav"]).delete()
            s.commit()

    def _ck(tokens, who):
        return {settings.auth_cookie_name: tokens[who]}

    def _h(tokens, who):
        return {"Authorization": f"Bearer {tokens[who]}"}

    def _act(ids, key):
        with SessionLocal() as s:
            a = s.get(TripActivity, ids[key])
            s.expunge(a)
            return a

    def _trip(ids):
        with SessionLocal() as s:
            t = s.get(Trip, ids["trip"])
            s.expunge(t)
            return t

    def _item_url(ids, key, step):
        return f"/trips/{ids['trip']}/activity/{ids[key]}/{step}"

    # ------------------------------------------------------------ an item (D-268)

    def test_cancel_an_item_keeps_it_marked_and_restore_is_exact(world):
        from app.trips import proposals
        ids, tk = world
        before = _act(ids, "flight")
        r = client.post(_item_url(ids, "flight", "cancel"), cookies=_ck(tk, "owner"),
                        headers={"HX-Prompt": "  Airline   cancelled it  "})
        assert r.status_code == 200 and 'id="timeline-body"' in r.text
        a = _act(ids, "flight")
        assert a.cancelled_at is not None and a.cancelled_by == ids["owner"]
        assert a.cancel_reason == "Airline cancelled it"              # one line, trimmed
        assert a.values == before.values and a.starts_at == before.starts_at   # nothing else moved
        assert not proposals.counts(a) and proposals.counts(_act(ids, "dinner"))
        html = client.get(f"/trips/{ids['trip']}", cookies=_ck(tk, "owner")).text
        assert "yn-cancelled-badge" in html and "Airline cancelled it" in html
        assert f"/activity/{ids['flight']}/restore" in html
        client.post(_item_url(ids, "flight", "restore"), cookies=_ck(tk, "owner"))
        a = _act(ids, "flight")
        assert a.cancelled_at is None and a.cancel_reason is None and a.values == before.values

    def test_a_cancelled_item_is_only_restored_and_a_note_cannot_be_cancelled(world):
        ids, tk = world
        assert client.post(_item_url(ids, "note", "cancel"),
                           cookies=_ck(tk, "owner")).status_code == 409
        client.post(_item_url(ids, "flight", "cancel"), cookies=_ck(tk, "owner"))
        for step, form in (("move", {"day": DAY, "time": "12:00"}), ("unlock", {})):
            r = client.post(_item_url(ids, "flight", step), data=form, cookies=_ck(tk, "owner"))
            assert r.status_code == 409 and "restore" in r.text.lower()

    def test_a_cancelled_item_leaves_the_card_count_the_snapshot_and_the_budget(world):
        from decimal import Decimal
        from app import expenses
        ids, tk = world
        with SessionLocal() as s:
            s.add(TripBudgetItem(trip_id=ids["trip"], owner_id=ids["owner"], title="Flight",
                                 category="transport", amount="100", currency="USD",
                                 rate="1", status="kept", activity_id=ids["flight"]))
            s.add(TripBudgetItem(trip_id=ids["trip"], owner_id=ids["owner"], title="Dinner",
                                 category="food", amount="40", currency="USD", rate="1",
                                 status="kept", activity_id=ids["dinner"]))
            s.get(Trip, ids["trip"]).expense_currency = "USD"
            s.commit()
        api = f"/api/v1/trips/{ids['trip']}"
        assert client.get(api, headers=_h(tk, "owner")).json()["trip"]["activity_count"] == 3
        r = client.patch(f"{api}/activities/{ids['flight']}", headers=_h(tk, "owner"),
                         json={"cancelled": True, "cancel_reason": "Strike"})
        assert r.status_code == 200 and r.json()["cancelled"] and r.json()["counts"] is False
        snap = client.get(api, headers=_h(tk, "owner")).json()
        assert ids["flight"] not in [a["id"] for a in snap["activities"]]    # older apps never see it
        assert snap["trip"]["activity_count"] == 2 and snap["trip"]["airports"] == []
        full = client.get(f"{api}?include_cancelled=true", headers=_h(tk, "owner")).json()
        got = {a["id"]: a for a in full["activities"]}[ids["flight"]]
        assert got["cancelled"] and got["cancel_reason"] == "Strike" and got["cancelled_at"]
        with SessionLocal() as s:
            plan = expenses.plan(s, s.get(Trip, ids["trip"]), s.get(User, ids["owner"]))
            by = {ln.item.title: ln for ln in plan.lines}
            assert by["Flight"].cancelled and not by["Dinner"].cancelled
            assert plan.planned == Decimal("40")                  # only what still counts
        r = client.patch(f"{api}/activities/{ids['flight']}", headers=_h(tk, "owner"),
                         json={"cancelled": False})
        assert r.json()["cancelled"] is False

    def test_only_editors_can_cancel_an_item(world):
        ids, tk = world
        for who, code in (("viewer", 403), ("stranger", 404)):
            r = client.post(_item_url(ids, "flight", "cancel"), cookies=_ck(tk, who))
            assert r.status_code == code
            r = client.patch(f"/api/v1/trips/{ids['trip']}/activities/{ids['flight']}",
                             headers=_h(tk, who), json={"cancelled": True})
            assert r.status_code == code
        assert _act(ids, "flight").cancelled_at is None
        # a traveller on the trip edits it, so may cancel an item
        assert client.post(_item_url(ids, "flight", "cancel"),
                           cookies=_ck(tk, "traveller")).status_code == 200

    # ------------------------------------------------------------ a trip (D-269)

    def test_cancel_a_trip_keeps_everything_and_restore_is_exact(world):
        ids, tk = world
        client.post(_item_url(ids, "flight", "cancel"), cookies=_ck(tk, "owner"))
        r = client.post(f"/trips/{ids['trip']}/cancel", cookies=_ck(tk, "owner"),
                        headers={"HX-Prompt": "Flights cancelled"})
        assert r.status_code == 200
        t = _trip(ids)
        assert t.cancelled_at is not None and t.cancel_reason == "Flights cancelled"
        with SessionLocal() as s:
            assert s.query(TripActivity).filter_by(trip_id=ids["trip"]).count() == 3
        html = client.get(f"/trips/{ids['trip']}", cookies=_ck(tk, "owner")).text
        assert "Flights cancelled" in html and "Restore trip" in html and "Cancel trip" not in html
        client.post(f"/trips/{ids['trip']}/restore", cookies=_ck(tk, "owner"))
        t = _trip(ids)
        assert t.cancelled_at is None and t.cancel_reason is None
        assert _act(ids, "flight").cancelled_at is not None      # the item stays cancelled on its own

    def test_a_cancelled_trip_has_its_own_tab_and_is_not_upcoming(world):
        from app.trips import nextup
        ids, tk = world
        assert nextup.date_status(_trip(ids), "2031-04-01") == "upcoming"
        client.post(f"/trips/{ids['trip']}/cancel", cookies=_ck(tk, "owner"))
        assert nextup.date_status(_trip(ids), "2031-04-01") == "cancelled"
        name = _trip(ids).name
        up = client.get("/trips", cookies=_ck(tk, "owner")).text
        assert name not in up and "Cancelled" in up                 # the tab appears
        cancelled = client.get("/trips/list?status=cancelled", cookies=_ck(tk, "owner")).text
        assert name in cancelled
        past = client.get("/trips/list?status=past", cookies=_ck(tk, "owner")).text
        assert name not in past

    def test_a_cancelled_trip_is_off_home_and_the_api_counts(world):
        from app.dashboard import _next_trip
        ids, tk = world
        trip = _trip(ids)
        assert _next_trip([trip], "2031-04-01")["id"] == ids["trip"]
        client.post(f"/trips/{ids['trip']}/cancel", cookies=_ck(tk, "owner"))
        assert _next_trip([_trip(ids)], "2031-04-01") is None
        api = f"/api/v1/trips/{ids['trip']}"
        s = client.get(api, headers=_h(tk, "owner")).json()["trip"]
        assert s["cancelled"] is True and s["cancelled_at"]       # still listed, never hidden

    def test_the_api_cancels_and_restores_a_trip_for_the_owner_only(world):
        ids, tk = world
        api = f"/api/v1/trips/{ids['trip']}"
        r = client.patch(api, headers=_h(tk, "owner"),
                         json={"cancelled": True, "cancel_reason": "Visa refused"})
        assert r.status_code == 200 and r.json()["cancel_reason"] == "Visa refused"
        r = client.patch(api, headers=_h(tk, "owner"), json={"cancelled": False})
        assert r.json()["cancelled"] is False and r.json()["cancel_reason"] is None
        # like deleting: a traveller edits the trip but doesn't cancel it for everyone
        for who, code in (("traveller", 403), ("viewer", 403), ("stranger", 404)):
            assert client.patch(api, headers=_h(tk, who), json={"cancelled": True}
                                ).status_code == code
            assert client.post(f"/trips/{ids['trip']}/cancel", cookies=_ck(tk, who)
                               ).status_code == code
        assert _trip(ids).cancelled_at is None

    def test_a_cancelled_trip_takes_nothing_in_by_itself_but_can_be_picked(world):
        from app import resolving
        from app.models import TravelItem
        ids, tk = world
        with SessionLocal() as s:
            item = TravelItem(owner_id=ids["owner"])
            owner = s.get(User, ids["owner"])
            assert [t.id for t in resolving._linkable_trips(s, item)] == [ids["trip"]]
            s.get(Trip, ids["trip"]).cancelled_at = datetime.now(timezone.utc)
            s.commit()
            assert resolving._linkable_trips(s, item) == []
            from app import scope
            ft = [t.id for t in s.query(Trip).filter(scope.filing_trip_filter(s, owner))]
            assert ids["trip"] in ft                              # still fileable by hand

    def test_the_capability_is_listed():
        from app import capabilities
        assert "cancellation" in capabilities.current()
