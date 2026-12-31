"""D-302 (YONDER-473) — a newer capture that disagrees with a hand correction.

The conflict itself is right (RULE-15): what a person typed is never silently
overwritten. These cover the way out: the review page shows both values, the
person picks, and the item can then be approved and logged. All data is invented.
"""
import copy
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

import rules  # noqa: E402
from app import authn  # noqa: E402
from app.committing import commit_item  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (Base, ItemKey, TravelItem, Trip, TripActivity,  # noqa: E402
                        TripTraveler, User)
from app.review.routes import _reresolve  # noqa: E402

NAME = "/lodging/property_name"
CITY = "/lodging/place/city"
NOW = datetime.now(timezone.utc).isoformat()
client = TestClient(app)


def _hotel(name="Hotel Larkspur", check_in="2027-03-01", check_out="2027-03-04", **extra):
    def at(day):
        return {"local": day, "precision": "date", "origin": "document"}
    return {"item_type": "lodging", "booking_status": "confirmed",
            "booking_reference": "ZZ473", "travelers": [],
            "lodging": {"property_name": name, "check_in": at(check_in),
                        "check_out": at(check_out),
                        "place": {"raw": "Testville", "city": "Testville"}}, **extra}


@pytest.fixture
def s(monkeypatch):
    assert "yonder_dev" not in settings.database_url
    Base.metadata.create_all(engine)
    monkeypatch.setattr(settings, "photon_url", "")
    for name in ("airtrail_token", "adventurelog_api_key"):
        monkeypatch.setattr(settings, name, "")

    def clean(session):
        for model in (ItemKey, TravelItem, TripActivity, TripTraveler):
            session.query(model).delete()
        session.query(Trip).filter(Trip.name.like("C473 %")).delete()
        session.query(User).filter(User.username.like("c473-%")).delete()
        session.commit()

    with SessionLocal() as session:
        clean(session)
        yield session
        session.rollback()
        clean(session)


def _capture(s, payload, *, sent="2027-01-01T00:00:00Z", owner_id=None, trip_id=None):
    item = TravelItem(item_type="lodging", schema_version="1.5.0", owner_id=owner_id,
                      trip_id=trip_id,
                      source={"type": "email", "ref": "c473", "received_at": NOW,
                              "document_timestamp": sent, "capture_context": {}},
                      extraction={"extractor": "llm", "confidence": 0.9,
                                  "payload": copy.deepcopy(payload)},
                      review={}, status={"extract": "ok", "resolve": "pending"})
    s.add(item)
    s.commit()
    _reresolve(s, item)
    s.refresh(item)
    return item


def _save(s, item, **data):
    r = client.post(f"/review/item/{item.id}/save", data=data)
    assert r.status_code == 200
    s.expire_all()
    return r.text


def _corrected(s, edits=None, **who):
    """A hotel whose name was corrected by hand, approved and logged to a trip."""
    trip = Trip(name="C473 Trip", source="manual", start_date="2027-02-25",
                end_date="2027-03-20", owner_id=who.get("owner_id"))
    s.add(trip)
    s.commit()
    first = _capture(s, _hotel(), trip_id=trip.id, **who)
    text = _save(s, first, **(edits or {f"f:{NAME}": "The Larkspur"}), and_approve="1")
    assert first.review["action_taken"] == "approved", text
    commit_item(s, first, None, None, dry_run=False)
    s.commit()
    return trip, first


def _newer(s, trip, **kw):
    payload = _hotel(check_in="2027-03-02", check_out="2027-03-06", **kw)
    return _capture(s, payload, sent="2027-01-05T00:00:00Z", trip_id=trip.id)


def _lodging(item):
    return item.extraction["payload"]["lodging"]


def _broken_rules(item):
    from app.review.routes import _rule_shape
    return [str(v) for v in rules.check_item(_rule_shape(item))]


def test_the_conflict_is_held_with_its_reason_and_both_values(s):
    trip, _ = _corrected(s)
    item = _newer(s, trip)
    assert item.revision["action"] == "conflict"
    assert item.review["required"] is True               # RULE-15b
    assert item.review["reasons"] == ["locked_field_conflict"]
    assert not [v for v in _broken_rules(item) if "RULE-15" in v]
    page = client.get(f"/review/item/{item.id}").text
    assert f'name="pick:{NAME}"' in page
    assert "The Larkspur" in page and "Hotel Larkspur" in page


@pytest.mark.parametrize("pick,name", [("mine", "The Larkspur"), ("new", "Hotel Larkspur")])
def test_picking_a_value_lets_it_be_approved_and_updates_the_trip(s, pick, name):
    trip, _ = _corrected(s)
    item = _newer(s, trip)
    _save(s, item, **{f"f:{NAME}": "Hotel Larkspur", f"pick:{NAME}": pick, "and_approve": "1"})
    assert item.review["action_taken"] == "approved" and not item.review["required"]
    assert item.revision["action"] == "update"
    assert _lodging(item)["property_name"] == name
    assert _lodging(item)["check_in"]["local"] == "2027-03-02"
    assert not _broken_rules(item)
    commit_item(s, item, None, None, dry_run=False)
    s.commit()
    (act,) = s.query(TripActivity).filter_by(trip_id=trip.id).all()
    assert name in str(act.values) and act.starts_at.startswith("2027-03-02")


def test_without_a_pick_it_stays_held(s):
    trip, _ = _corrected(s)
    item = _newer(s, trip)
    page = _save(s, item, **{f"f:{NAME}": "Hotel Larkspur", "and_approve": "1"})
    assert item.review.get("action_taken") != "approved"
    assert item.revision["action"] == "conflict" and item.review["required"] is True
    assert "Not approved yet" in page


def test_every_conflicting_field_needs_its_own_pick(s):
    trip, _ = _corrected(s, {f"f:{NAME}": "The Larkspur", f"f:{CITY}": "Old Testville"})
    item = _newer(s, trip)
    _save(s, item, **{f"pick:{NAME}": "new", "and_approve": "1"})
    assert item.review.get("action_taken") != "approved"
    page = client.get(f"/review/item/{item.id}").text
    assert f'name="pick:{CITY}"' in page and f'name="pick:{NAME}"' not in page
    _save(s, item, **{f"pick:{CITY}": "mine", "and_approve": "1"})
    assert item.review["action_taken"] == "approved"
    assert _lodging(item)["place"]["city"] == "Old Testville"


def test_typing_a_third_value_settles_it_and_stays_protected(s):
    trip, _ = _corrected(s)
    item = _newer(s, trip)
    _save(s, item, **{f"f:{NAME}": "Larkspur House", "and_approve": "1"})
    assert item.review["action_taken"] == "approved"
    assert _lodging(item)["property_name"] == "Larkspur House"
    later = _capture(s, _hotel(check_in="2027-03-03", check_out="2027-03-07"),
                     sent="2027-01-09T00:00:00Z", trip_id=trip.id)
    assert later.revision["action"] == "conflict"
    # The value to keep is the one typed last, not the first correction.
    page = client.get(f"/review/item/{later.id}").text
    assert "You corrected it to <b>Larkspur House</b>" in page
    _save(s, later, **{f"pick:{NAME}": "mine", "and_approve": "1"})
    assert _lodging(later)["property_name"] == "Larkspur House"
    assert later.review["action_taken"] == "approved"


def test_correcting_an_update_by_hand_does_not_block_it(s):
    """Nothing on the first capture was corrected, so there is no conflict: the
    person's own edit to the newer one must not be held against them."""
    trip = Trip(name="C473 Plain", source="manual", start_date="2027-02-25",
                end_date="2027-03-20")
    s.add(trip)
    s.commit()
    _capture(s, _hotel(), trip_id=trip.id)
    item = _newer(s, trip)
    assert item.revision["action"] == "update"
    _save(s, item, **{f"f:{NAME}": "The Larkspur", "and_approve": "1"})
    assert item.review["action_taken"] == "approved"
    # …and it protects that correction, though the next email only repeats the
    # name the first one had.
    later = _capture(s, _hotel(check_in="2027-03-03", check_out="2027-03-07"),
                     sent="2027-01-09T00:00:00Z", trip_id=trip.id)
    assert later.revision["action"] == "conflict"


def test_keeping_your_value_protects_it_next_time_and_taking_the_new_one_does_not(s):
    for pick, then in (("mine", "conflict"), ("new", "update")):
        trip, _ = _corrected(s)
        item = _newer(s, trip)
        _save(s, item, **{f"pick:{NAME}": pick, "and_approve": "1"})
        later = _capture(s, _hotel(name="Larkspur Inn", check_in="2027-03-03"),
                         sent="2027-01-09T00:00:00Z", trip_id=trip.id)
        assert later.revision["action"] == then, pick
        s.query(ItemKey).delete()
        s.query(TravelItem).delete()
        s.commit()


def test_a_pick_lapses_if_the_earlier_correction_changes_after_it(s):
    trip, first = _corrected(s)
    item = _newer(s, trip)
    _save(s, item, **{f"pick:{NAME}": "new"})
    assert item.revision["action"] == "update"
    _save(s, first, **{f"f:{NAME}": "Larkspur Annexe"})
    _reresolve(s, item)
    assert item.revision["action"] == "conflict"


def test_an_older_document_is_still_held_and_says_why(s):
    """RULE-14 is untouched: only the reason shown is fixed."""
    trip, _ = _corrected(s)
    old = _capture(s, _hotel(check_in="2027-03-02"), sent="2026-12-01T00:00:00Z",
                   trip_id=trip.id)
    _save(s, old, **{f"pick:{NAME}": "new", "and_approve": "1"})
    assert old.review["required"] is True and old.review["reasons"] == ["stale_document"]
    assert old.revision["action"] == "conflict"
    assert f'name="pick:{NAME}"' not in client.get(f"/review/item/{old.id}").text


def test_a_cancellation_that_disagrees_cancels_once_settled(s):
    trip, _ = _corrected(s)
    item = _capture(s, {**_hotel(), "booking_status": "cancelled"},
                    sent="2027-01-05T00:00:00Z", trip_id=trip.id)
    assert item.revision["action"] == "conflict"
    _save(s, item, **{f"pick:{NAME}": "mine", "and_approve": "1"})
    assert item.revision["action"] == "supersede"
    assert item.review["action_taken"] == "approved"


def test_someone_else_can_neither_see_nor_settle_it(s, monkeypatch):
    alice, bob = (User(username=f"c473-{n}", auth_source="local") for n in ("alice", "bob"))
    s.add_all([alice, bob])
    s.commit()
    trip, _ = _corrected(s, owner_id=alice.id)
    item = _capture(s, _hotel(check_in="2027-03-02"), sent="2027-01-05T00:00:00Z",
                    owner_id=alice.id, trip_id=trip.id)
    assert item.revision["action"] == "conflict"
    monkeypatch.setattr(settings, "auth_required", True)
    hdr = {"Authorization": f"Bearer {authn.issue_access_token(bob)}"}
    seen = client.get(f"/review/item/{item.id}", headers=hdr, follow_redirects=False)
    sent = client.post(f"/review/item/{item.id}/save", data={f"pick:{NAME}": "new"},
                       headers=hdr, follow_redirects=False)
    assert "The Larkspur" not in seen.text and seen.status_code != 200
    assert sent.status_code != 200
    s.expire_all()
    assert item.revision["action"] == "conflict"
