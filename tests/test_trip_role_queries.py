"""D-285: lists read everyone's place on their trips once, not once per trip, and
the answers stay those of the one-trip checks."""
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import event  # noqa: E402

from app import authn, scope  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (Base, TravelerIdentity, Trip, TripActivity, TripMember,  # noqa: E402
                        TripTraveler, User)

Base.metadata.create_all(engine)
client = TestClient(app)


@pytest.fixture
def made(monkeypatch):
    """Rows added through `add`, removed again afterwards."""
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "auth_cookie_secure", False)
    rows = []
    with SessionLocal() as s:
        def add(row):
            s.add(row)
            s.flush()
            rows.append(row)
            return row
        yield s, add
        s.rollback()
        for row in reversed(rows):
            s.delete(row)
            s.flush()
        s.commit()


def _user(add, name, **kw):
    tag = uuid.uuid4().hex[:6]
    t = add(TravelerIdentity(display_name=f"RQ {name} {tag}", kind="guest"))
    return add(User(username=f"rq-{name}-{tag}", auth_source="local", traveler_id=t.id, **kw))


@pytest.mark.parametrize("demo", [False, True])
def test_a_list_gives_the_same_roles_as_one_trip_at_a_time(made, monkeypatch, demo):
    s, add = made
    now = datetime.now(timezone.utc)
    owner = _user(add, "owner")
    lets_look = _user(add, "lets-look", share_with_admins=True, support_until=now + timedelta(days=1))
    ended = _user(add, "ended", share_with_admins=True, support_until=now - timedelta(days=1))
    people = [owner, lets_look, _user(add, "mate"), _user(add, "admin", is_admin=True), None]
    trips = []
    for owned_by in (owner.id, lets_look.id, ended.id, None, "rq-no-such-account"):
        for on_roster in (False, True):
            for shared in (False, True):
                t = add(Trip(name="RQ trip", owner_id=owned_by))
                for u in people[2:4]:
                    if on_roster:
                        add(TripTraveler(trip_id=t.id, traveler_id=u.traveler_id))
                    if shared:
                        add(TripMember(trip_id=t.id, user_id=u.id))
                trips.append(t)
    s.commit()
    monkeypatch.setattr(settings, "demo_mode", demo)
    seen = set()
    for user in people:
        loaded = scope.Loaded(s, user, trips)
        blank = scope.Loaded(s, user, [])        # a trip it wasn't told about
        for t in trips:
            for check in (scope.trip_role, scope.can_edit_trip, scope.sees_proposals,
                          scope._trip_by_support):
                one = check(s, user, t)
                assert check(s, user, t, loaded) == check(s, user, t, blank) == one, (
                    check.__name__, user and user.username, t.owner_id)
            seen.add(scope.trip_role(s, user, t))
    assert seen == {"owner", "traveller", "admin", "viewer", None}


def _queries(path, user):
    n = []

    def count(*_):
        n.append(1)
    event.listen(engine, "before_cursor_execute", count)
    try:
        r = client.get(path, headers={"Authorization": f"Bearer {authn.issue_access_token(user)}"})
    finally:
        event.remove(engine, "before_cursor_execute", count)
    # Not a sign-in step it was sent to instead.
    assert r.status_code == 200 and r.url.path == path, r.url
    return len(n)


@pytest.mark.parametrize("path", ["/api/v1/trips", "/trips", "/", "/api/v1/dashboard",
                                  "/api/v1/trips/{trip}/shares", "/trips/{trip}"])
def test_more_trips_or_shares_take_no_more_queries(made, path):
    s, add = made
    owner, viewer = _user(add, "owner"), _user(add, "viewer")
    mine = add(Trip(name="RQ mine", owner_id=owner.id))
    who = owner if "{trip}" in path else viewer

    def more(n):
        for _ in range(n):
            t = add(Trip(name="RQ shared", owner_id=owner.id, start_date="2031-01-01",
                         end_date="2031-01-05"))
            add(TripActivity(trip_id=t.id, type="note", starts_at="2031-01-02",
                             values={"title": "RQ", "when": "2031-01-02"}))
            add(TripMember(trip_id=t.id, user_id=viewer.id))
            add(TripMember(trip_id=mine.id, user_id=_user(add, "extra").id))
        s.commit()
        return _queries(path.replace("{trip}", mine.id), who)

    few = more(5)
    assert more(15) == few
