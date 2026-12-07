"""SPEC-8 §16 / D-252 (YONDER-406), part 1: firm and proposed times — the
predicates, the hotel's tentative times, who sees a proposal and what counts.
Moving and locking come with the endpoints (D-253). All names, places and
amounts here are invented."""
import sys
import uuid
from decimal import Decimal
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


def _a(type_="event", starts_at="", **values):
    return NS(type=type_, starts_at=starts_at, values=values, proposed_start=None,
              proposed_end=None, proposed_by=None, proposed_at=None)


# --------------------------------------------------------------- predicates

def test_an_undated_item_is_a_pure_proposal_but_a_note_never_is():
    assert proposals.is_pure_proposal(_a(starts_at=""))
    assert proposals.is_pure_proposal(_a(starts_at=None))
    assert not proposals.is_pure_proposal(_a(starts_at="2031-05-02T10:00"))
    assert not proposals.is_pure_proposal(_a("note", ""))      # owner, 2026-11-26


def test_counting_drops_pure_proposals_and_keeps_order():
    firm, prop, note = _a(starts_at="2031-05-02"), _a(), _a("note")
    assert proposals.counting([note, prop, firm]) == [note, firm]
    assert [proposals.plan_status(x) for x in (firm, prop, note)] == ["firm", "proposed", "firm"]
    assert proposals.counts(firm) and not proposals.counts(prop)


# --------------------------------------------------------------- hotel times

def test_a_date_only_hotel_gets_a_3pm_check_in_and_11am_check_out_as_a_proposal():
    h = _a("lodging", "2031-05-01", when="2031-05-01", endWhen="2031-05-04")
    assert proposals.seed_hotel_times(h)
    assert (h.proposed_start, h.proposed_end) == ("2031-05-01T15:00", "2031-05-04T11:00")
    assert h.proposed_by is None and h.proposed_at is not None
    assert h.values == {"when": "2031-05-01", "endWhen": "2031-05-04"}   # firm untouched (D-06)


def test_hotel_seeding_skips_what_it_should():
    no_end = _a("lodging", "2031-05-01", when="2031-05-01")
    assert proposals.seed_hotel_times(no_end) and no_end.proposed_end is None
    timed = _a("lodging", "2031-05-01T16:00", when="2031-05-01T16:00")
    assert not proposals.seed_hotel_times(timed) and timed.proposed_start is None
    held = _a("lodging", "2031-05-01", when="2031-05-01")
    held.proposed_start = "2031-05-01T13:00"
    assert not proposals.seed_hotel_times(held) and held.proposed_start == "2031-05-01T13:00"
    assert not proposals.seed_hotel_times(_a("event", "2031-05-01", when="2031-05-01"))


# --------------------------------------------------------------- recapture

def test_a_recapture_that_books_the_proposed_time_spends_the_proposal():
    a = _a(starts_at="2031-05-02T14:00", when="2031-05-02T14:00")
    a.proposed_start, a.proposed_by = "2031-05-02T14:00", "someone"
    proposals.settle_after_recapture(a)
    assert (a.proposed_start, a.proposed_end, a.proposed_by, a.proposed_at) == (None,) * 4


def test_a_recapture_at_another_time_keeps_the_proposal():
    a = _a(starts_at="2031-05-02T16:00", when="2031-05-02T16:00")
    a.proposed_start = "2031-05-02T14:00"
    proposals.settle_after_recapture(a)
    assert a.proposed_start == "2031-05-02T14:00"
    plain = _a(starts_at="2031-05-02T16:00", when="2031-05-02T16:00")
    proposals.settle_after_recapture(plain)
    assert plain.proposed_start is None


if DEPS:
    from app import authn, expenses, scope
    from app.config import settings
    from app.db import SessionLocal, engine
    from app.main import app
    from app.models import (Base, Trip, TripActivity, TripBudgetItem, TripMember,
                            User)

    Base.metadata.create_all(engine)
    client = TestClient(app)

    @pytest.fixture()
    def world(monkeypatch):
        monkeypatch.setattr(settings, "auth_required", True)
        tag = uuid.uuid4().hex[:6]
        with SessionLocal() as s:
            users = {n: User(username=f"tp-{n}-{tag}", auth_source="local")
                     for n in ("owner", "viewer", "stranger")}
            s.add_all(users.values())
            s.flush()
            trip = Trip(name=f"Tp trip {tag}", source="manual", owner_id=users["owner"].id,
                        start_date="2031-05-01", end_date="2031-05-04",
                        expense_currency="EUR")
            s.add(trip)
            s.flush()
            acts = {
                "firm": TripActivity(trip_id=trip.id, type="event",
                                     starts_at="2031-05-02T10:00",
                                     values={"name": "Example fair",
                                             "when": "2031-05-02T10:00"}),
                "proposal": TripActivity(trip_id=trip.id, type="event", starts_at="",
                                         values={"name": "Example proposal dinner"}),
                "note": TripActivity(trip_id=trip.id, type="note", starts_at="",
                                     values={"title": "Example packing note"}),
                "hotel": TripActivity(trip_id=trip.id, type="lodging", starts_at="2031-05-01",
                                      values={"name": "Example Hotel", "when": "2031-05-01",
                                              "endWhen": "2031-05-04"}),
            }
            s.add_all([TripMember(trip_id=trip.id, user_id=users["viewer"].id),
                       *acts.values()])
            s.commit()
            ids = {"trip": trip.id, **{n: u.id for n, u in users.items()},
                   **{k: a.id for k, a in acts.items()}}
            tokens = {n: authn.issue_access_token(u) for n, u in users.items()}
        yield ids, tokens
        with SessionLocal() as s:
            s.query(TripBudgetItem).filter_by(trip_id=ids["trip"]).delete()
            s.query(TripActivity).filter_by(trip_id=ids["trip"]).delete()
            s.query(TripMember).filter_by(trip_id=ids["trip"]).delete()
            s.query(Trip).filter_by(id=ids["trip"]).delete()
            s.query(User).filter(User.id.in_([ids[n] for n in ("owner", "viewer", "stranger")])
                                 ).delete(synchronize_session=False)
            s.commit()

    def _bearer(tokens, who):
        return {"Authorization": f"Bearer {tokens[who]}"}

    def test_a_new_date_only_hotel_is_seeded_once_and_never_again(world):
        ids, _ = world
        with SessionLocal() as s:
            h = s.get(TripActivity, ids["hotel"])
            assert (h.proposed_start, h.proposed_end) == ("2031-05-01T15:00", "2031-05-04T11:00")
            h.proposed_start = h.proposed_end = None        # someone cleared them
            h.values = {**h.values, "notes": "late arrival"}
            s.commit()
        with SessionLocal() as s:
            h = s.get(TripActivity, ids["hotel"])
            assert h.proposed_start is None and h.proposed_end is None

    def test_api_snapshot_hides_pure_proposals_from_a_viewer(world):
        ids, tokens = world
        url = f"/api/v1/trips/{ids['trip']}"
        everyone = {ids["firm"], ids["proposal"], ids["note"], ids["hotel"]}
        got = {a["id"] for a in client.get(url, headers=_bearer(tokens, "owner")).json()["activities"]}
        assert got == everyone
        got = {a["id"] for a in client.get(url, headers=_bearer(tokens, "viewer")).json()["activities"]}
        assert got == everyone - {ids["proposal"]}
        assert client.get(url, headers=_bearer(tokens, "stranger")).status_code == 404

    def test_trip_summary_counts_only_what_the_person_sees(world):
        ids, tokens = world
        for who, n in (("owner", 4), ("viewer", 3)):
            trips = client.get("/api/v1/trips", headers=_bearer(tokens, who)).json()
            mine = [t for t in (trips if isinstance(trips, list) else trips["trips"])
                    if t["id"] == ids["trip"]]
            assert mine and mine[0]["activity_count"] == n, who

    def test_trip_page_and_edit_form_hide_a_pure_proposal_from_a_viewer(world):
        ids, tokens = world
        page = f"/trips/{ids['trip']}"
        edit = f"{page}/activity/{ids['proposal']}/edit"

        def get(url, who):
            return client.get(url, cookies={settings.auth_cookie_name: tokens[who]},
                              follow_redirects=False)
        owner = get(page, "owner")
        assert owner.status_code == 200 and "Example proposal dinner" in owner.text
        viewer = get(page, "viewer")
        assert viewer.status_code == 200
        assert "Example fair" in viewer.text and "Example packing note" in viewer.text
        assert "Example proposal dinner" not in viewer.text
        assert get(edit, "owner").status_code == 200
        assert get(edit, "viewer").status_code == 404

    def test_visible_activities_and_sees_proposals(world):
        ids, _ = world
        with SessionLocal() as s:
            trip = s.get(Trip, ids["trip"])
            owner, viewer = s.get(User, ids["owner"]), s.get(User, ids["viewer"])
            assert scope.sees_proposals(s, owner, trip)
            assert not scope.sees_proposals(s, viewer, trip)
            assert len(scope.visible_activities(s, owner, trip)) == 4
            seen = {a.id for a in scope.visible_activities(s, viewer, trip)}
            assert ids["proposal"] not in seen and len(seen) == 3

    def test_a_cost_planned_for_a_proposal_is_shown_but_not_summed(world):
        ids, _ = world
        with SessionLocal() as s:
            s.add_all([TripBudgetItem(trip_id=ids["trip"], owner_id=ids["owner"],
                                      title="Example dinner budget", category="food",
                                      amount="80.00", currency="EUR", rate="1",
                                      status="kept", activity_id=ids["proposal"]),
                       TripBudgetItem(trip_id=ids["trip"], owner_id=ids["owner"],
                                      title="Example fair tickets", category="activities",
                                      amount="20.00", currency="EUR", rate="1",
                                      status="kept", activity_id=ids["firm"])])
            s.commit()
            p = expenses.plan(s, s.get(Trip, ids["trip"]), s.get(User, ids["owner"]))
            assert p.planned == Decimal("20.00")
            assert [ln.item.title for ln in p.lines if ln.proposed] == ["Example dinner budget"]
