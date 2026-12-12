"""YONDER-422 — a booking's price into the trip's Costs when it's logged (D-263).

The brief's fixtures (a prepaid flight, a pay-at-property stay, a deposit and
balance, a foreign-currency booking), plus a two-leg flight logged once, the
amendment rules (update; hand edits and hand deletes left alone), "don't log
costs", a capturer who isn't on the trip, and who can see what was logged
(D-183). Invented people, places and references throughout."""
import sys
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    from fastapi.testclient import TestClient
    DEPS = True
except ImportError:
    DEPS = False

pytestmark = pytest.mark.skipif(not DEPS, reason="needs the app")

if DEPS:
    from app import authn, committing
    from app import rates
    from app.db import SessionLocal, engine
    from app.main import app
    from app.models import (Base, TravelerIdentity, TravelItem, Trip, TripActivity,
                            TripActivityTraveler, TripBudgetItem, TripBudgetTraveler,
                            TripExpense, TripExpenseShare, TripTraveler, User)

    Base.metadata.create_all(engine)
    client = TestClient(app)

NOW = "2026-12-04T09:00:00Z"
EUR = lambda a: {"amount": a, "currency": "EUR"}          # noqa: E731


def _date(d):
    return {"local": d, "precision": "date", "origin": "document"}


def _dt(d):
    return {"local": d, "precision": "datetime", "origin": "document"}


def _stay(ref, payment, name="Villa Example"):
    return {"item_type": "lodging", "booking_status": "confirmed", "booking_reference": ref,
            "travelers": [], "cost": payment.get("total"), "payment": payment,
            "lodging": {"property_name": name, "lodging_kind": "vacation_rental",
                        "place": {"raw": "Lagos", "name": name, "city": "Lagos"},
                        "check_in": _date("2027-03-17"), "check_out": _date("2027-03-21")}}


def _leg(ref, number, dep, arr, when, payment):
    return {"item_type": "flight", "booking_status": "confirmed", "booking_reference": ref,
            "travelers": [], "cost": payment.get("total"), "payment": payment,
            "flight": {"flight_number": number,
                       "marketing_carrier": {"name": "Example Air", "iata": "EX"},
                       "departure": {"place": {"raw": dep, "iata": dep}, "time": _dt(when)},
                       "arrival": {"place": {"raw": arr, "iata": arr}, "time": _dt(when)}}}


def _pay(total=None, paid=None, due=None, due_date=None):
    return {"total": total, "paid": paid, "due": due, "due_date": due_date}


@pytest.fixture()
def w():
    with SessionLocal() as s:
        _teardown(s)
        pat, sam, kim = (TravelerIdentity(display_name=f"BC {n}", kind="guest")
                         for n in ("Pat", "Sam", "Kim"))
        s.add_all([pat, sam, kim]); s.flush()
        u_pat = User(username="bc-pat", auth_source="local", traveler_id=pat.id,
                     email="bc-pat@example.test")
        u_kim = User(username="bc-kim", auth_source="local", traveler_id=kim.id,
                     email="bc-kim@example.test")
        u_out = User(username="bc-out", auth_source="local", email="bc-out@example.test")
        s.add_all([u_pat, u_kim, u_out]); s.flush()
        trip = Trip(name="BC Algarve", source="manual", owner_id=u_pat.id,
                    start_date="2027-03-17", end_date="2027-03-24")
        s.add(trip); s.flush()
        for t, role in ((pat, "owner"), (sam, "companion"), (kim, "companion")):
            s.add(TripTraveler(trip_id=trip.id, traveler_id=t.id, role=role))
        s.commit()
        yield {"pat": pat.id, "sam": sam.id, "kim": kim.id, "u_pat": u_pat.id,
               "u_kim": u_kim.id, "u_out": u_out.id, "trip": trip.id}
        _teardown(s)


def _teardown(s):
    tids = [t.id for t in s.query(Trip).filter(Trip.name.like("BC %"))]
    eids = [e.id for e in s.query(TripExpense).filter(TripExpense.trip_id.in_(tids))]
    bids = [b.id for b in s.query(TripBudgetItem).filter(TripBudgetItem.trip_id.in_(tids))]
    aids = [a.id for a in s.query(TripActivity).filter(TripActivity.trip_id.in_(tids))]
    for model, col, ids in ((TripExpenseShare, TripExpenseShare.expense_id, eids),
                            (TripExpense, TripExpense.id, eids),
                            (TripBudgetTraveler, TripBudgetTraveler.budget_item_id, bids),
                            (TripBudgetItem, TripBudgetItem.id, bids),
                            (TripActivityTraveler, TripActivityTraveler.activity_id, aids),
                            (TripActivity, TripActivity.id, aids),
                            (TripTraveler, TripTraveler.trip_id, tids),
                            (TravelItem, TravelItem.trip_id, tids),
                            (Trip, Trip.id, tids)):
        s.query(model).filter(col.in_(ids)).delete(synchronize_session=False)
    s.query(User).filter(User.username.like("bc-%")).delete(synchronize_session=False)
    s.query(TravelerIdentity).filter(TravelerIdentity.display_name.like("BC %")).delete(
        synchronize_session=False)
    s.commit()


def _log(w, payload, *, key, owner="u_pat", review=None, group=None, revision=None):
    """Capture → approve → log, as the commit job does (Run·dere only)."""
    with SessionLocal() as s:
        it = TravelItem(item_type=payload["item_type"], schema_version="1.5.0",
                        owner_id=w[owner], trip_id=w["trip"], canonical_key=key,
                        booking_group_id=group,
                        source={"type": "gmail", "ref": "bc", "received_at": NOW},
                        extraction={"extractor": "llm", "payload": payload},
                        resolution={"outcome": "resolved", "targets": ["yonder.activity"]},
                        review={"action_taken": "approved", **(review or {})},
                        revision=revision, status={"extract": "ok", "resolve": "ok"})
        s.add(it); s.flush()
        env = committing.commit_item(s, it, None, None, identities=[], dry_run=False,
                                     external=False)
        s.commit()
        return it.id, next((r for r in env["results"] if r["target"] == "yonder.costs"), None)


def _costs(w):
    with SessionLocal() as s:
        plan = s.query(TripBudgetItem).filter_by(trip_id=w["trip"]).all()
        paid = s.query(TripExpense).filter_by(trip_id=w["trip"]).all()
        shares = {e.id: sorted(sh.traveler_id for sh in s.query(TripExpenseShare)
                               .filter_by(expense_id=e.id)) for e in paid}
        tagged = {b.id: sorted(t.traveler_id for t in s.query(TripBudgetTraveler)
                               .filter_by(budget_item_id=b.id)) for b in plan}
        s.expunge_all()
        return plan, paid, shares, tagged


def test_prepaid_flight_is_a_plan_line_and_its_actual(w):
    _, row = _log(w, _leg("BCQZ7K", "214", "YYZ", "LIS", "2027-03-16T21:15",
                          _pay(total=EUR(1284.5), paid=EUR(1284.5))), key="bc-f1")
    assert row["ok"] and row["operation"] == "create", row
    (plan,), (paid,), shares, tagged = _costs(w)
    assert (plan.amount, plan.currency, plan.status, plan.source) == ("1284.5", "EUR",
                                                                      "kept", "capture")
    assert (paid.amount, paid.payer_id, paid.budget_item_id) == ("1284.5", w["pat"], plan.id)
    assert paid.spent_on == "2026-12-04" and paid.category == "transport"
    with SessionLocal() as s:
        act = s.query(TripActivity).filter_by(trip_id=w["trip"]).one()
    assert plan.activity_id == paid.activity_id == act.id
    # Nobody named on the booking: the whole roster shares it (D-175).
    assert shares[paid.id] == tagged[plan.id] == sorted([w["pat"], w["sam"], w["kim"]])


def test_pay_at_property_is_a_plan_line_with_its_due_date(w):
    _log(w, _stay("BC-HB55", _pay(total=EUR(640), due=EUR(640), due_date="2027-03-17"),
                  name="Casa Example"), key="bc-l1")
    (plan,), paid, _, _ = _costs(w)
    assert not paid and (plan.amount, plan.due_on, plan.category) == ("640", "2027-03-17",
                                                                      "lodging")
    pat = {"Authorization": f"Bearer {_token(w['u_pat'])}"}
    out = client.get(f"/api/v1/trips/{w['trip']}/expenses", headers=pat).json()
    line = next(b for b in out["plan"]["items"] if b["id"] == plan.id)
    assert line["due_on"] == "2027-03-17" and line["source"] == "capture"


def test_deposit_and_balance_is_one_plan_line_with_the_deposit_spent(w):
    _log(w, _stay("BC-VX90", _pay(total=EUR(1200), paid=EUR(300), due=EUR(900),
                                  due_date="2027-03-01")), key="bc-l2")
    (plan,), (paid,), _, _ = _costs(w)
    assert (plan.amount, plan.due_on) == ("1200", "2027-03-01")
    assert (paid.amount, paid.budget_item_id) == ("300", plan.id)


def test_foreign_currency_converts_through_the_trip_rate_table(w, monkeypatch):
    monkeypatch.setattr(rates, "fetch", lambda frm, to, day: (Decimal("1.5"), day))
    with SessionLocal() as s:
        s.get(Trip, w["trip"]).expense_currency = "CAD"
        s.commit()
    _log(w, _stay("BC-EU1", _pay(total=EUR(200), paid=EUR(200))), key="bc-l3")
    (plan,), (paid,), _, _ = _costs(w)
    assert (paid.currency, paid.rate, paid.rate_source) == ("EUR", "1.5", "frankfurter")
    assert plan.rate == "1.5"


def _captured(w, payload, *, key, owner="u_pat"):
    """A leg captured but not logged yet, as when one email carries both legs."""
    with SessionLocal() as s:
        s.add(TravelItem(item_type=payload["item_type"], schema_version="1.5.0",
                         owner_id=w[owner], trip_id=w["trip"], canonical_key=key,
                         source={"type": "gmail", "ref": "bc", "received_at": NOW},
                         extraction={"extractor": "llm", "payload": payload},
                         review={"action_taken": "approved"}))
        s.commit()


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_one_fare_on_every_flight_is_split_between_them(w, order):
    """D-266: the fare isn't broken out per flight, so each flight takes an
    equal share, logged with its own timeline item; the first flight takes the
    rounding cent, whichever leg is logged first."""
    fare = _pay(total=EUR(980.01), paid=EUR(980.01))
    legs = [(_leg("BCSP44", "500", "LIS", "FAO", "2027-03-17T08:00", fare), "bc-sp1"),
            (_leg("BCSP44", "501", "FAO", "LIS", "2027-03-24T18:00", fare), "bc-sp2")]
    for payload, key in legs:
        _captured(w, payload, key=key)
    rows = {}
    for i in order:
        rows[i] = _log(w, legs[i][0], key=legs[i][1])[1]
    assert rows[0]["operation"] == rows[1]["operation"] == "create"
    assert "its share of EUR 980.01 across 2 flights" in rows[0]["text"]
    plan, paid, _, _ = _costs(w)
    with SessionLocal() as s:
        act = {a.source_item_key: a.id for a in s.query(TripActivity).filter_by(trip_id=w["trip"])}
    by_act = {b.activity_id: b.amount for b in plan}
    assert by_act == {act["bc-sp1"]: "490.01", act["bc-sp2"]: "490"}
    assert sorted(e.amount for e in paid) == ["490", "490.01"]
    assert {e.budget_item_id for e in paid} == {b.id for b in plan}
    # Logging a leg again changes nothing.
    _, again = _log(w, legs[0][0], key="bc-sp1")
    assert again["operation"] == "skip" and len(_costs(w)[0]) == 2


def test_a_booking_logged_whole_stays_whole(w):
    """A leg logged before its booking's other flights were captured (or before
    D-266) logged the whole fare: the later flights add nothing to it."""
    fare = _pay(total=EUR(980), paid=EUR(980))
    _, first = _log(w, _leg("BCRT22", "300", "LIS", "FAO", "2027-03-17T08:00", fare),
                    key="bc-leg1")
    _, second = _log(w, _leg("BCRT22", "301", "FAO", "LIS", "2027-03-24T18:00", fare),
                     key="bc-leg2")
    plan, paid, _, _ = _costs(w)
    assert len(plan) == 1 and len(paid) == 1
    assert first["operation"] == "create"
    assert second.get("skipped") == "already logged with another part of this booking"
    # Logging the same booking again changes nothing.
    _log(w, _leg("BCRT22", "300", "LIS", "FAO", "2027-03-17T08:00", fare), key="bc-leg1")
    assert len(_costs(w)[0]) == 1


def test_a_booking_s_other_legs_never_rewrite_its_costs(w):
    """Per-leg fares, or a flight and hotel under one itinerary number: the
    first item's costs stay as logged, whatever the second one prints."""
    _log(w, _leg("BCPL33", "410", "LIS", "OPO", "2027-03-18T09:00",
                 _pay(total=EUR(120), paid=EUR(120))), key="bc-pl1")
    _, row = _log(w, _stay("BCPL33", _pay(total=EUR(400), paid=EUR(400))), key="bc-pl2")
    assert row["operation"] == "skip"
    (plan,), (paid,), _, _ = _costs(w)
    assert (plan.amount, paid.amount) == ("120", "120")


def test_an_amendment_updates_what_nobody_touched(w):
    _log(w, _stay("BC-AM1", _pay(total=EUR(500), paid=EUR(100))), key="bc-am")
    _, row = _log(w, _stay("BC-AM1", _pay(total=EUR(560), paid=EUR(160),
                                          due_date="2027-03-10")), key="bc-am")
    assert row["operation"] == "update", row
    (plan,), (paid,), _, _ = _costs(w)
    assert (plan.amount, plan.due_on, paid.amount) == ("560", "2027-03-10", "160")


def test_an_amendment_leaves_hand_edits_and_hand_deletes_alone(w):
    from app import expenses
    _log(w, _stay("BC-AM2", _pay(total=EUR(500), paid=EUR(100))), key="bc-am2")
    with SessionLocal() as s:
        user, trip = s.get(User, w["u_pat"]), s.get(Trip, w["trip"])
        b = s.query(TripBudgetItem).filter_by(trip_id=w["trip"]).one()
        expenses.update_budget(s, user, trip, b, {"amount": "520"})       # a hand edit
        expenses.delete(s, s.query(TripExpense).filter_by(trip_id=w["trip"]).one())
        s.commit()
    _, row = _log(w, _stay("BC-AM2", _pay(total=EUR(600), paid=EUR(200))), key="bc-am2")
    states = {c["slot"]: c["state"] for c in row["costs"]}
    assert states == {"plan": "changed by hand, left as it is",
                      "paid": "deleted by hand, not added again"}
    (plan,), paid, _, _ = _costs(w)
    assert plan.amount == "520" and not paid


def test_a_bare_cost_from_before_payment_logs_nothing(w):
    """Real captures showed pre-1.5.0 `cost` values were often a bag fee: only
    `payment` reaches Costs."""
    old = _stay("BC-OLD", _pay(total=EUR(47)))
    old.pop("payment")
    _, row = _log(w, old, key="bc-old")
    assert row is None and _costs(w)[0] == []


def test_a_booking_with_hand_entered_costs_is_not_counted_twice(w):
    """A cost typed by hand and linked to the booking's timeline item already
    counts it: an amended confirmation logs nothing more, in the preview too."""
    from app import expenses
    stay = _stay("BC-HAND", _pay(total=EUR(300), paid=EUR(300)))
    stay["payment"] = None                                  # logged before it had a price
    _log(w, stay, key="bc-hand")
    with SessionLocal() as s:
        act = s.query(TripActivity).filter_by(trip_id=w["trip"]).one()
        expenses.create(s, s.get(User, w["u_pat"]), s.get(Trip, w["trip"]),
                        expenses.ExpenseInput(amount="310", currency="EUR",
                                              payer_id=w["pat"], activity_id=act.id,
                                              source="web"))
        s.commit()
    priced = _stay("BC-HAND", _pay(total=EUR(300), paid=EUR(300)))
    with SessionLocal() as s:                                  # the logging preview
        it = TravelItem(item_type="lodging", owner_id=w["u_pat"], trip_id=w["trip"],
                        canonical_key="bc-hand", extraction={"payload": priced},
                        resolution={"targets": ["yonder.activity"]},
                        review={"action_taken": "approved"})
        s.add(it); s.flush()
        env = committing.commit_item(s, it, None, None, identities=[], dry_run=True,
                                     external=False)
        s.rollback()
    dry = next(r for r in env["results"] if r["target"] == "yonder.costs")
    assert dry["skipped"] == "already in Costs, entered by hand"
    _, row = _log(w, priced, key="bc-hand")
    assert row["skipped"] == "already in Costs, entered by hand"
    plan, paid, _, _ = _costs(w)
    assert plan == [] and [e.amount for e in paid] == ["310"]


def test_costs_off_and_the_reviewers_payer(w):
    _, row = _log(w, _stay("BC-OFF", _pay(total=EUR(90), paid=EUR(90))), key="bc-off",
                  review={"costs_off": True})
    assert row["skipped"] == "costs switched off on review" and _costs(w)[0] == []
    _log(w, _stay("BC-PAYR", _pay(total=EUR(90), paid=EUR(90))), key="bc-pay",
         review={"cost_payer_id": w["sam"]})
    assert _costs(w)[1][0].payer_id == w["sam"]


def test_a_capturer_off_the_roster_logs_the_booking_but_no_costs(w):
    _, row = _log(w, _stay("BC-OUT", _pay(total=EUR(70), paid=EUR(70))), key="bc-out",
                  owner="u_out")
    assert row["operation"] == "skip" and "isn't a traveller" in row["skipped"]
    with SessionLocal() as s:
        assert s.query(TripActivity).filter_by(trip_id=w["trip"]).count() == 1
    assert _costs(w)[:2] == ([], [])


def test_only_the_people_on_a_booking_see_its_costs(w):
    """D-183: tagged on the booking → on its costs; another traveller on the
    trip sees neither the Actual nor the Plan line."""
    _log(w, _stay("BC-VIS", _pay(total=EUR(300), paid=EUR(300))), key="bc-vis",
         review={"traveler_ids": [w["pat"], w["sam"]]})
    with SessionLocal() as s:
        act = s.query(TripActivity).filter_by(trip_id=w["trip"]).one()
        on_it = sorted(t.traveler_id for t in
                       s.query(TripActivityTraveler).filter_by(activity_id=act.id))
    (plan,), (paid,), shares, tagged = _costs(w)
    assert shares[paid.id] == tagged[plan.id] == on_it
    assert w["kim"] not in on_it
    kim = {"Authorization": f"Bearer {_token(w['u_kim'])}"}
    out = client.get(f"/api/v1/trips/{w['trip']}/expenses", headers=kim).json()
    assert paid.id not in {e["id"] for e in out["expenses"]}
    assert plan.id not in {b["id"] for b in out["plan"]["items"]}


def test_the_logging_preview_matches_what_logging_does(w):
    """Dry run: "Add" for a new booking, "Update" for an amended price, and
    nothing promised for costs that will be left alone."""
    stay = lambda total: _stay("BC-DRY", _pay(total=EUR(total)))   # noqa: E731

    def preview(total):
        with SessionLocal() as s:
            it = TravelItem(item_type="lodging", owner_id=w["u_pat"], trip_id=w["trip"],
                            canonical_key="bc-dry", extraction={"payload": stay(total)},
                            resolution={"targets": ["yonder.activity"]},
                            review={"action_taken": "approved"})
            s.add(it); s.flush()
            env = committing.commit_item(s, it, None, None, identities=[], dry_run=True,
                                         external=False)
            s.rollback()
        return next(r for r in env["results"] if r["target"] == "yonder.costs")
    assert preview(100)["operation"] == "create"
    _log(w, stay(100), key="bc-dry")
    assert preview(100)["skipped"] == "already logged"
    up = preview(150)
    assert up["operation"] == "update"
    assert up["text"] == "Update its Costs to a Plan line of EUR 150.00"
    assert _costs(w)[0][0].amount == "100"                 # a preview writes nothing


def test_the_preview_says_what_reaches_costs(w):
    from app.review.summary import write_preview
    payload = _stay("BC-PV", _pay(total=EUR(1200), paid=EUR(300), due_date="2027-03-01"))
    lines = [r["text"] for r in write_preview(payload, {"targets": ["yonder.activity"]})]
    assert ("Add a Plan line of EUR 1,200.00, due 2027-03-01 and an Actual of EUR 300.00 "
            "paid to the trip's Costs") in lines
    off = write_preview(payload, {"targets": ["yonder.activity"]}, costs_off=True)
    assert not any("Costs" in r["text"] for r in off)


def _token(uid):
    with SessionLocal() as s:
        return authn.issue_access_token(s.get(User, uid))
