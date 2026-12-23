"""D-285: a trip's owner is offered only people they know, and asks anyone else by
exact username or email. The owner can't tell whether an account exists, and the
other person sees nothing of the trip but its name and dates until they accept.
"""
import re
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from app import account_purge, authn, trip_sharing  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (Base, TravelerIdentity, Trip, TripMember, TripShareRequest,  # noqa: E402
                        TripTraveler, User)

Base.metadata.create_all(engine)
client = TestClient(app, follow_redirects=False)
API = "/api/v1"
NAMES = ("ana", "ben", "sam", "tess", "vera", "gone", "leaving", "ada")


class World:
    def __init__(self):
        self.tag = uuid.uuid4().hex[:6]
        with SessionLocal() as s:
            ben_t = TravelerIdentity(display_name=f"SR Ben {self.tag}", kind="guest")
            tess_t = TravelerIdentity(display_name=f"SR Tess {self.tag}", kind="guest")
            s.add_all([ben_t, tess_t])
            s.flush()
            self.users = {}
            for n in NAMES:
                u = User(username=self.name(n), email=self.mail(n), auth_source="local",
                         is_admin=n == "ada", is_active=n != "gone",
                         traveler_id={"ben": ben_t.id, "tess": tess_t.id}.get(n))
                if n == "leaving":
                    u.deletion_due_at = datetime.now(timezone.utc) + timedelta(days=3)
                s.add(u)
                self.users[n] = u
            s.flush()
            ana = self.users["ana"].id
            trip = Trip(name=f"SR trip {self.tag}", owner_id=ana, start_date="2031-05-01",
                        end_date="2031-05-09", notes="SR private notes")
            past = Trip(name=f"SR past {self.tag}", owner_id=ana)
            open_trip = Trip(name=f"SR open {self.tag}")
            s.add_all([trip, past, open_trip])
            s.flush()
            # Tess travels on this trip; Ben travelled on, and Vera could view, another.
            s.add_all([TripTraveler(trip_id=trip.id, traveler_id=tess_t.id),
                       TripTraveler(trip_id=past.id, traveler_id=ben_t.id),
                       TripMember(trip_id=past.id, user_id=self.users["vera"].id)])
            s.commit()
            self.trip, self.past, self.open = trip.id, past.id, open_trip.id
            self.heads = {n: {"Authorization": f"Bearer {authn.issue_access_token(u)}"}
                          for n, u in self.users.items()}
            self.ids = {n: u.id for n, u in self.users.items()}
            self.traveller_ids = [ben_t.id, tess_t.id]

    def name(self, who):
        return f"sr-{who}-{self.tag}"

    def mail(self, who):
        return f"{who}-{self.tag}@example.test"

    def ask(self, typed, who="ana", trip=None):
        return client.post(f"{API}/trips/{trip or self.trip}/share-requests",
                           headers=self.heads[who], json={"who": typed})

    def shares(self, who="ana", trip=None):
        return client.get(f"{API}/trips/{trip or self.trip}/shares",
                          headers=self.heads[who]).json()

    def inbox(self, who):
        return client.get(f"{API}/share-requests", headers=self.heads[who]).json()

    def answer(self, who, request_id, what):
        return client.post(f"{API}/share-requests/{request_id}/{what}", headers=self.heads[who])

    def sees(self, who, trip=None):
        return client.get(f"{API}/trips/{trip or self.trip}",
                          headers=self.heads[who]).status_code == 200


@pytest.fixture
def w(monkeypatch):
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "auth_cookie_secure", False)
    world = World()
    yield world
    trips = [world.trip, world.past, world.open]
    with SessionLocal() as s:
        for M in (TripShareRequest, TripMember, TripTraveler):
            s.query(M).filter(M.trip_id.in_(trips)).delete(synchronize_session=False)
        s.query(Trip).filter(Trip.id.in_(trips)).delete(synchronize_session=False)
        s.query(User).filter(User.id.in_(world.ids.values())).delete(synchronize_session=False)
        s.query(TravelerIdentity).filter(TravelerIdentity.id.in_(world.traveller_ids)).delete(
            synchronize_session=False)
        s.commit()


def _names(w, rows):
    """Of this world's people (other files leave accounts in the shared database)."""
    return {n for n in NAMES if w.name(n) in {r["username"] for r in rows}}


# ------------------------------------------------------------------ who is offered
def test_only_people_the_owner_knows_are_offered(w):
    assert _names(w, w.shares()["choices"]) == {"ben", "vera"}
    page = client.get(f"/trips/{w.trip}", headers=w.heads["ana"]).text
    assert w.name("ben") in page and w.name("sam") not in page and w.name("ada") not in page


def test_an_admin_gives_an_ownerless_trip_people_from_the_whole_server(w):
    assert {"sam", "ana", "ben"} <= _names(w, w.shares("ada", w.open)["choices"])


@pytest.mark.parametrize("who", ["sam", "gone", "leaving"])
def test_an_id_outside_the_list_is_refused_as_if_it_were_nobodys(w, who):
    url = f"{API}/trips/{w.trip}/shares"
    real = client.post(url, headers=w.heads["ana"], json={"user_id": w.ids[who]})
    made_up = client.post(url, headers=w.heads["ana"], json={"user_id": str(uuid.uuid4())})
    assert (real.status_code, real.json()) == (made_up.status_code, made_up.json())
    client.post(f"/trips/{w.trip}/share", headers=w.heads["ana"], data={"user_id": w.ids[who]})
    assert w.shares()["shares"] == []


# ------------------------------------------------------------------ what the owner learns
def _blur(value, w, typed):
    """An answer without what always differs: ids, times and the text itself
    (every name, as some of those typed are on the page anyway)."""
    text = re.sub(r"[0-9a-f]{8}-[0-9a-f-]{27}", "ID", str(value)).replace(typed, "NAME")
    text = re.sub(rf"sr-[a-z]+-{w.tag}", "NAME", text)
    return re.sub(r"\d{4}-\d\d-\d\dT[\d:.]+(Z|\+00:00)?", "WHEN", text)


def test_every_kind_of_person_gets_the_owner_the_same_answer(w):
    """Real, made up, closed, leaving, the owner, a traveller, someone known."""
    kinds = [w.name("sam"), w.mail("sam"), w.name("nobody"), w.mail("nobody"), w.name("gone"),
             w.name("leaving"), w.name("ana"), w.name("tess"), w.name("ben")]
    seen = set()
    for typed in kinds:
        first, again = w.ask(typed), w.ask(typed)
        web = client.post(f"/trips/{w.trip}/share-request", headers=w.heads["ana"],
                          data={"who": typed})
        waiting = w.shares()["requests"]
        assert [r["who"] for r in waiting] == [typed]
        page = client.get(f"/trips/{w.trip}", headers=w.heads["ana"]).text
        panel = page[page.index('id="sec-sharing"'):]
        gone = client.delete(f"{API}/trips/{w.trip}/share-requests/{waiting[0]['id']}",
                             headers=w.heads["ana"])
        seen.add(_blur([first.status_code, first.json(), again.status_code, again.json(),
                        web.status_code, web.headers["location"], panel, gone.status_code,
                        w.shares()], w, typed))
    assert len(seen) == 1


def test_a_no_looks_like_no_answer_yet(w):
    w.ask(w.name("sam"))
    before = w.shares()
    assert w.answer("sam", w.inbox("sam")[0]["id"], "decline").status_code == 204
    assert w.shares() == before and not w.sees("sam") and w.inbox("sam") == []


def test_a_no_outlasts_asking_again(w):
    w.ask(w.name("sam"))
    w.answer("sam", w.inbox("sam")[0]["id"], "decline")
    w.ask(w.name("sam"))
    w.ask(w.mail("sam").upper())
    client.delete(f"{API}/trips/{w.trip}/share-requests/{w.shares()['requests'][0]['id']}",
                  headers=w.heads["ana"])
    w.ask(w.name("sam"))
    assert w.inbox("sam") == []


def test_a_deleted_account_leaves_the_owners_list_as_it_was(w):
    w.ask(w.name("sam"))
    before = w.shares()
    with SessionLocal() as s:
        account_purge._surviving_trips(s, w.ids["sam"], None, account_purge.Result())
        s.commit()
        assert s.query(TripShareRequest).filter_by(user_id=w.ids["sam"]).count() == 0
    assert w.shares() == before
    with SessionLocal() as s:                     # the one who asked: all theirs go
        account_purge._surviving_trips(s, w.ids["ana"], None, account_purge.Result())
        s.commit()
    assert w.shares()["requests"] == []


def test_a_request_never_lands_on_someone_who_takes_the_name_later(w):
    w.ask(w.name("later"))
    with SessionLocal() as s:
        s.get(User, w.ids["sam"]).username = w.name("later")
        s.commit()
    assert w.inbox("sam") == []


def test_an_email_finds_its_account_not_a_username_that_copies_it(w):
    with SessionLocal() as s:
        s.get(User, w.ids["ben"]).username = w.mail("sam")
        s.commit()
    w.ask(w.mail("sam"))
    assert len(w.inbox("sam")) == 1 and w.inbox("ben") == []


def test_there_is_a_limit_and_cancelling_does_not_reset_it(w):
    for i in range(trip_sharing.MAX_LIVE):
        assert w.ask(f"nobody{i}-{w.tag}").status_code == 201
    client.delete(f"{API}/trips/{w.trip}/share-requests/{w.shares()['requests'][0]['id']}",
                  headers=w.heads["ana"])
    real, made_up = w.ask(w.name("sam")), w.ask(w.name("nobody"))
    assert real.status_code == made_up.status_code == 422 and real.json() == made_up.json()
    for blank in ("", "   ", "x" * 256):
        assert w.ask(blank).status_code == 422


# ------------------------------------------------------------------ the other person
def test_accepting_lets_them_view_and_nothing_showed_before(w):
    w.ask(w.name("sam"))
    [asked] = w.inbox("sam")
    assert (asked["from_username"], asked["trip_name"]) == (w.name("ana"), f"SR trip {w.tag}")
    assert set(asked) == {"id", "from_username", "trip_name", "start_date", "end_date",
                          "expires_at"}
    assert not w.sees("sam")
    # Being asked makes nobody known: neither is offered the other.
    assert "sam" not in _names(w, w.shares()["choices"])
    for page in ("/", "/trips"):
        assert f"SR trip {w.tag}" in client.get(page, headers=w.heads["sam"]).text
    first = w.answer("sam", asked["id"], "accept")
    assert first.status_code == 200 and first.json()["my_role"] == "viewer"
    assert w.answer("sam", asked["id"], "accept").status_code == 200      # sent twice
    body = w.shares()
    assert _names(w, body["shares"]) == {"sam"} and body["requests"] == []
    assert w.inbox("sam") == []


def test_after_being_removed_an_old_yes_is_worth_nothing(w):
    w.ask(w.name("sam"))
    rid = w.inbox("sam")[0]["id"]
    w.answer("sam", rid, "accept")
    client.delete(f"{API}/trips/{w.trip}/shares/{w.ids['sam']}", headers=w.heads["ana"])
    assert w.answer("sam", rid, "accept").status_code == 404 and not w.sees("sam")
    w.ask(w.name("sam"))                          # but they can be asked again
    assert len(w.inbox("sam")) == 1


def test_only_the_person_asked_can_answer(w):
    w.ask(w.name("sam"))
    rid = w.inbox("sam")[0]["id"]
    for who in ("ben", "ada", "ana"):
        for what in ("accept", "decline"):
            assert w.answer(who, rid, what).status_code == 404
            client.post(f"/trips/share-requests/{rid}/{what}", headers=w.heads[who])
        assert w.inbox(who) == []
    assert not w.sees("ben") and len(w.inbox("sam")) == 1


def _cancel(w, s):
    s.query(TripShareRequest).filter_by(trip_id=w.trip).update(
        {"cancelled_at": datetime.now(timezone.utc)})


def _expire(w, s):
    s.query(TripShareRequest).filter_by(trip_id=w.trip).update(
        {"expires_at": datetime.now(timezone.utc) - timedelta(minutes=1)})


def _hand_over(w, s):
    s.get(Trip, w.trip).owner_id = w.ids["ben"]


def _close_the_owner(w, s):
    s.get(User, w.ids["ana"]).is_active = False


@pytest.mark.parametrize("change", [_cancel, _expire, _hand_over, _close_the_owner])
def test_a_request_ends_when_it_should(w, change):
    w.ask(w.name("sam"))
    rid = w.inbox("sam")[0]["id"]
    with SessionLocal() as s:
        change(w, s)
        s.commit()
    assert w.inbox("sam") == [] and w.answer("sam", rid, "accept").status_code == 404
    assert not w.sees("sam")


def test_expired_requests_are_deleted_daily(w):
    w.ask(w.name("sam"))
    w.ask(w.name("nobody"), trip=w.past)
    with SessionLocal() as s:
        _expire(w, s)
        s.commit()
        trip_sharing.expire_due(s)
        assert [r.trip_id for r in s.query(TripShareRequest)
                .filter(TripShareRequest.trip_id.in_([w.trip, w.past]))] == [w.past]


# ------------------------------------------------------------------ who may ask
def test_only_the_owner_asks_cancels_or_sees_the_requests(w):
    w.ask(w.name("sam"))
    rid = w.shares()["requests"][0]["id"]
    for who, code in (("tess", 403), ("ada", 404), ("sam", 404)):
        assert w.ask(w.name("ben"), who).status_code == code
        assert client.delete(f"{API}/trips/{w.trip}/share-requests/{rid}",
                             headers=w.heads[who]).status_code == code
    body = w.shares("tess")
    assert body["requests"] == [] and body["choices"] == []
    assert w.name("sam") not in client.get(f"/trips/{w.trip}", headers=w.heads["tess"]).text
    # Another trip's owner can't cancel it through their own trip.
    client.delete(f"{API}/trips/{w.past}/share-requests/{rid}", headers=w.heads["ana"])
    assert len(w.inbox("sam")) == 1


def test_an_ownerless_trips_requests_end_when_it_gets_an_owner(w):
    w.ask(w.name("sam"), "ada", w.open)
    assert len(w.inbox("sam")) == 1
    client.post(f"/trips/{w.open}/owner", headers=w.heads["ada"], data={"user_id": w.ids["ben"]})
    assert w.inbox("sam") == [] and w.shares("ben", w.open)["requests"] == []


def test_the_sharing_forms_come_back_to_the_tab(w):
    """They are plain form posts: anything but a redirect is a blank page."""
    for path, data in (("share", {"user_id": w.ids["ben"]}),
                       ("unshare", {"user_id": w.ids["ben"]}), ("share-request", {"who": "x"}),
                       ("share-request/cancel", {"request_id": "x"})):
        r = client.post(f"/trips/{w.trip}/{path}", headers=w.heads["ana"], data=data)
        assert (r.status_code, r.headers["location"]) == (303, f"/trips/{w.trip}#sharing"), path
