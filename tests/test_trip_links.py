"""SPEC-14 §3 to §5, §7: sharing a trip with someone on another server, the host's
side. The other server is played by `Guest`, which holds an invitation and nothing
else. All data is invented."""
import json
import logging
import re
import secrets
import sys
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from app import (account_purge, authn, link_payload, link_routes, models as m, oauth,  # noqa: E402
                 server_identity, trip_links, trip_outgoing)
from app.config import settings  # noqa: E402
from app.db import SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.trips import who  # noqa: E402
from app.trips.types import all_types  # noqa: E402

m.Base.metadata.create_all(engine)
client = TestClient(app, follow_redirects=False)
API, HOST = "/api/v1", "https://host.example.test"
NOW = datetime.now(timezone.utc)
SECRET = "SECRETCODE"                 # in every place `details` covers
NEVER = "neverleaves"                 # in every place no link may show


class Guest:
    """Another server: it has the invitation's address, and makes its credential."""

    def __init__(self, url):
        self.base, self.code = url.split("/join#")
        self.credential = secrets.token_urlsafe(32)
        self.id = str(uuid.uuid4())

    def preview(self):
        return client.post("/link/v1/preview", json={"code": self.code})

    def join(self, **kw):
        return client.post("/link/v1/join", json={
            "code": self.code, "credential": self.credential, "name": "Benji",
            "server_id": self.id, "server": "ben.example.test", **kw})

    @property
    def head(self):
        return {"Authorization": f"Bearer {self.credential}"}

    def trip(self, etag=None):
        return client.get("/link/v1/trip", headers={
            **self.head, **({"If-None-Match": etag} if etag else {})})

    def leave(self):
        return client.delete("/link/v1/trip", headers=self.head)


class World:
    """Ana owns a trip with Tess (who has an account) and Mum (who doesn't). Vera can
    view it, Sam can't, Ada is an admin."""

    def __init__(self):
        self.tag = uuid.uuid4().hex[:6]
        with SessionLocal() as s:
            people = {n: m.TravelerIdentity(display_name=f"{n.title()} {self.tag}", kind="guest")
                      for n in ("ana", "tess", "mum")}
            s.add_all(people.values())
            s.flush()
            users = {n: m.User(username=f"tl-{n}-{self.tag}", email=f"{n}-{self.tag}@example.test",
                               auth_source="local", is_admin=n == "ada",
                               traveler_id=people[n].id if n in people else None)
                     for n in ("ana", "tess", "vera", "sam", "ada")}
            s.add_all(users.values())
            s.flush()
            people["mum"].owner_id = users["ana"].id
            trip = m.Trip(name=f"Links {self.tag}", owner_id=users["ana"].id,
                          start_date="2031-05-01", end_date="2031-05-09")
            other = m.Trip(name=f"Other {self.tag}", owner_id=users["ana"].id)
            open_trip = m.Trip(name=f"Open {self.tag}")
            s.add_all([trip, other, open_trip])
            s.flush()
            s.add_all([m.TripTraveler(trip_id=trip.id, traveler_id=p.id) for p in people.values()])
            s.add(m.TripMember(trip_id=trip.id, user_id=users["vera"].id))
            s.commit()
            self.trip, self.other, self.open = trip.id, other.id, open_trip.id
            self.ids = {n: u.id for n, u in users.items()}
            self.people = {n: p.id for n, p in people.items()}
            self.names = {n: u.username for n, u in users.items()}
            self.heads = {n: {"Authorization": f"Bearer {authn.issue_access_token(u)}"}
                          for n, u in users.items()}

    def invite(self, who="ana", trip=None, **body):
        return client.post(f"{API}/trips/{trip or self.trip}/links", headers=self.heads[who],
                           json={"role": "viewer", "name": "Ben", **body})

    def guest(self, joined=True, **body):
        r = self.invite(**body)
        assert r.status_code == 201, r.text
        g = Guest(r.json()["url"])
        g.link = r.json()["link"]["id"]
        if joined:
            assert g.join().status_code == 200
        return g

    def links(self, who="ana", trip=None):
        r = client.get(f"{API}/trips/{trip or self.trip}/links", headers=self.heads[who])
        assert r.status_code == 200, r.text
        return r.json()["links"]

    def remove(self, link, who="ana"):
        return client.delete(f"{API}/trips/{self.trip}/links/{link}", headers=self.heads[who])

    def change(self, model, key, **values):
        with SessionLocal() as s:
            for k, v in values.items():
                setattr(s.get(model, key), k, v)
            s.commit()

    def item(self, type, values=None, **kw):
        with SessionLocal() as s:
            row = m.TripActivity(trip_id=self.trip, type=type, values=values or {},
                                 starts_at=(values or {}).get("when", ""), **kw)
            s.add(row)
            s.commit()
            return row.id


@pytest.fixture
def w(monkeypatch):
    for k, v in (("auth_required", True), ("auth_cookie_secure", False), ("links_host", True),
                 ("public_base_url", HOST), ("demo_mode", False)):
        monkeypatch.setattr(settings, k, v)
    for limiter in (link_routes.code_limiter, link_routes.bad_credential_limiter,
                    link_routes.link_limiter, trip_links.email_limiter):
        monkeypatch.setattr(limiter, "_hits", {})
    world = World()
    yield world
    with SessionLocal() as s:
        for t in s.query(m.Trip).filter(m.Trip.id.in_([world.trip, world.other, world.open])):
            from app.trips.purge import purge_trip
            purge_trip(s, t)
        s.query(m.TripLink).delete()
        s.query(m.AccountEvent).filter(m.AccountEvent.user_id.in_(world.ids.values())).delete()
        s.query(m.User).filter(m.User.id.in_(world.ids.values())).delete()
        s.query(m.TravelerIdentity).filter(
            m.TravelerIdentity.id.in_(world.people.values())
            | m.TravelerIdentity.owner_id.in_(world.ids.values())).delete()
        s.commit()


# ------------------------------------------------------------------ the whole way round
def test_invite_preview_join_read_leave(w):
    walk = w.item("lodging", {"name": "Hotel Example", "when": "2031-05-02T15:00"})
    g = w.guest(joined=False)
    assert g.base == HOST and re.fullmatch(r"[\w-]{43}", g.code)
    assert client.get("/join").status_code == 200

    for _ in range(2):                                 # looking doesn't use it up
        seen = g.preview()
        assert seen.status_code == 200 and seen.headers["cache-control"] == "no-store"
    assert seen.json() == {
        "version": 1, "server_id": server_identity.server_id(), "role": "viewer",
        "details": False, "invited_by": f"Ana {w.tag}",
        "trip": {"name": f"Links {w.tag}", "start_date": "2031-05-01", "end_date": "2031-05-09"}}

    assert g.join().status_code == 200
    first = g.trip()
    doc = first.json()
    assert doc["trip"]["ref"] == w.trip and [a["ref"] for a in doc["timeline"]] == [walk]
    assert {p["name"] for p in doc["people"]} == {f"{n} {w.tag}" for n in ("Ana", "Tess", "Mum")}
    assert not any(p["is_you"] for p in doc["people"])

    # Unchanged: 304, also through a proxy that marks the tag weak. Changed: the new one.
    etag = first.headers["etag"]
    for tag in (etag, f"W/{etag}", f'"x", {etag}'):
        again = g.trip(tag)
        assert again.status_code == 304 and not again.content
    w.change(m.Trip, w.trip, name="Renamed")
    assert g.trip(etag).json()["trip"]["name"] == "Renamed"

    (row,) = w.links()
    assert (row["guest_name"], row["guest_server"]) == ("Benji", "ben.example.test")
    assert row["joined_at"] and row["last_seen_at"] and row["expires_at"] is None

    assert g.leave().status_code == 204
    assert w.links() == [] and g.trip().status_code == 410


def test_the_web_page_shows_the_link_once(w):
    web = {"Cookie": f"{settings.auth_cookie_name}="}
    with SessionLocal() as s:
        web["Cookie"] += authn.issue_web_token(s.get(m.User, w.ids["ana"]))
    r = client.post(f"/trips/{w.trip}/links", headers=web,
                    data={"role": "traveller", "traveler_id": w.people["mum"]})
    (url,) = set(re.findall(rf"{HOST}/join#[\w-]{{43}}", r.text))
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert "location" not in r.headers and "set-cookie" not in r.headers
    # "New link" on the list, with exactly the fields that form has.
    page = client.get(f"/trips/{w.trip}", headers=web).text
    form = next(f for f in re.findall(r"<form.*?</form>", page, re.S) if ">New link<" in f)
    fields = dict(re.findall(r'type="hidden" name="(\w+)" value="([^"]*)"', form))
    r = client.post(f"/trips/{w.trip}/links", headers=web, data=fields)
    assert r.status_code == 200 and Guest(url).preview().status_code == 404
    g = Guest(re.search(rf"{HOST}/join#[\w-]{{43}}", r.text)[0])
    assert g.join(name="<b>Mum</b>").status_code == 200
    page = client.get(f"/trips/{w.trip}", headers=web).text
    assert "&lt;b&gt;Mum&lt;/b&gt;" in page and "<b>Mum</b>" not in page
    assert "ben.example.test" in page and g.code not in page

    (row,) = w.links()
    r = client.post(f"/trips/{w.trip}/links/{row['id']}/remove", headers=web)
    assert (r.status_code, r.headers["location"]) == (303, f"/trips/{w.trip}#sharing")
    assert g.trip().status_code == 410
    bad = client.post(f"/trips/{w.trip}/links", headers=web, data={"role": "viewer"})
    assert bad.status_code == 400 and "Type a name" in bad.text


# ------------------------------------------------------------------ codes
def test_every_bad_code_gets_the_same_answer(w):
    used, cancelled, expired, closed = (w.guest(joined=False, name=n) for n in "abcd")
    used.join()
    used.credential = secrets.token_urlsafe(32)            # somebody else with the link
    w.remove(cancelled.link)
    w.change(m.TripLink, expired.link, code_expires_at=NOW - timedelta(seconds=1))
    wrong, odd = Guest(f"{HOST}/join#{secrets.token_urlsafe(32)}"), Guest(f"{HOST}/join#x")
    bad = [used, cancelled, expired, wrong, odd]
    answers = {(r.status_code, r.text, json.dumps(sorted(r.headers.items())))
               for g in bad for r in (g.preview(), g.join())}
    assert len(answers) == 1 and {a[0] for a in answers} == {404}
    # Nor can one be used while nobody could take it back.
    w.change(m.User, w.ids["ana"], is_active=False)
    assert closed.preview().status_code == closed.join().status_code == 404
    w.change(m.User, w.ids["ana"], is_active=True)
    assert closed.join().status_code == 200


def test_a_lost_answer_to_join_can_be_asked_for_again(w):
    g = w.guest()
    assert g.join().status_code == 200
    assert g.trip().status_code == 200
    with SessionLocal() as s:
        events = s.query(m.AccountEvent).filter_by(user_id=w.ids["ana"], action="link_joined")
        assert events.count() == 1


def test_a_new_invitation_replaces_the_unused_one(w):
    old, new = w.guest(joined=False), w.guest(joined=False, name="ben")
    assert old.preview().status_code == 404 and new.preview().status_code == 200
    assert len(w.links()) == 1


def test_a_credential_is_for_one_link_only(w):
    first, second = w.guest(), w.guest(joined=False, name="Bea")
    second.credential = first.credential
    assert second.join().status_code == 404
    first.leave()
    assert second.join().status_code == 404                # nor one that ended
    second.credential = secrets.token_urlsafe(32)
    assert second.join().status_code == 200


def test_two_servers_joining_at_once(w):
    """One conditional UPDATE decides. Run on Postgres too, where both really wait."""
    for _ in range(5):
        invited = w.guest(joined=False, name=uuid.uuid4().hex)
        rivals = []
        for _ in range(6):
            g = Guest(f"{HOST}/join#{invited.code}")
            rivals.append(g)
        start, codes = threading.Barrier(len(rivals)), {}

        def go(g):
            start.wait()
            with SessionLocal() as s:
                codes[g] = trip_links.join(s, g.code, g.credential, name=None,
                                           server_id=g.id, server=None) is not None
        threads = [threading.Thread(target=go, args=(g,)) for g in rivals]
        [t.start() for t in threads]
        [t.join() for t in threads]
        (winner,) = [g for g in rivals if codes.get(g)]
        assert len(codes) == len(rivals)
        assert [g.trip().status_code for g in rivals if g is not winner] == [401] * 5
        assert winner.trip().status_code == 200


# ------------------------------------------------------------------ credentials
def test_a_link_credential_opens_nothing_else(w):
    g = w.guest(name="Ben")
    for path in ("/trips", f"/trips/{w.trip}", f"/trips/{w.trip}/links", f"/trips/{w.other}",
                 "/auth/me"):
        assert client.get(API + path, headers=g.head).status_code == 401, path
    assert client.get(f"/trips/{w.trip}", headers=g.head).status_code == 303      # to sign in
    cookie = {"Cookie": f"{settings.auth_cookie_name}={g.credential}"}
    assert client.get(f"/trips/{w.trip}", headers=cookie).status_code == 303
    assert client.post("/mcp", headers=g.head, json={}).status_code == 401
    assert client.post("/ingest", headers={"X-Api-Key": g.credential}, json={}).status_code == 401


def test_no_other_token_works_on_link_routes(w):
    g = w.guest(joined=False)
    with SessionLocal() as s:
        ana = s.get(m.User, w.ids["ana"])
        tokens = [oauth.create_pat(s, ana, "links")[1], authn.issue_access_token(ana),
                  authn.issue_web_token(ana), authn.create_refresh_token(s, ana), g.code]
    for t in tokens:
        for call in (client.get, client.delete):
            assert call("/link/v1/trip", headers={"Authorization": f"Bearer {t}"}
                        ).status_code == 401
    cookie = {"Cookie": f"{settings.auth_cookie_name}={tokens[2]}"}
    assert client.get("/link/v1/trip", headers=cookie).status_code == 401
    with SessionLocal() as s:
        s.query(m.PersonalApiToken).filter_by(user_id=w.ids["ana"]).delete()
        s.query(m.RefreshToken).filter_by(user_id=w.ids["ana"]).delete()
        s.commit()


def test_an_ended_link_is_told_so_for_a_year_and_holds_nothing(w):
    g = w.guest(role="traveller", name=None, traveler_id=w.people["mum"])
    w.remove(g.link)
    assert g.trip().status_code == g.leave().status_code == 410
    assert g.join().status_code == 404
    with SessionLocal() as s:
        row = s.get(m.TripLink, g.link)
        kept = {c.name for c in m.TripLink.__table__.columns if getattr(row, c.name)}
        assert kept == {"id", "credential_hash", "ended_at", "created_at"}
        assert who.roster_ids(s, w.trip).count(w.people["mum"]) == 1     # still travelling
        trip_links.tidy(s)
        assert s.get(m.TripLink, g.link)
        row.ended_at = NOW - timedelta(days=trip_links.REMEMBER_DAYS + 1)
        s.commit()
        trip_links.tidy(s)
    assert g.trip().status_code == 401


def test_last_seen_is_written_once_an_hour(w):
    g = w.guest()
    g.trip()
    first = w.links()[0]["last_seen_at"]
    g.trip()
    assert w.links()[0]["last_seen_at"] == first
    w.change(m.TripLink, g.link, last_seen_at=NOW - timedelta(hours=2))
    g.trip()
    assert w.links()[0]["last_seen_at"] >= first


# ------------------------------------------------------------------ who controls a link
def test_only_whoever_decides_who_sees_the_trip(w):
    g = w.guest()
    path = f"{API}/trips/{w.trip}/links"
    for who_, status in (("tess", 403), ("vera", 403), ("sam", 404), ("ada", 404)):
        h = w.heads[who_]
        answers = [client.get(path, headers=h), w.invite(who_), w.remove(g.link, who_),
                   client.patch(f"{path}/{g.link}", headers=h, json={"details": True})]
        assert [r.status_code for r in answers] == [status] * 4, who_
        assert "Benji" not in client.get(f"/trips/{w.trip}", headers=h).text
    # An admin reading under support access sees the trip, and not this.
    w.change(m.User, w.ids["ana"], share_with_admins=True)
    assert client.get(path, headers=w.heads["ada"]).status_code == 403
    # Someone else's link through a trip of one's own.
    assert client.delete(f"{API}/trips/{w.other}/links/{g.link}",
                         headers=w.heads["ana"]).status_code == 204
    assert g.trip().status_code == 200
    # An ownerless trip is an admin's to share (D-211).
    assert w.invite("ada", w.open).status_code == 201


def test_a_travellers_link_is_for_someone_without_an_account(w):
    offered = client.get(f"{API}/trips/{w.trip}/links", headers=w.heads["ana"]).json()
    assert [t["id"] for t in offered["travellers"]] == [w.people["mum"]]
    for body in ({"traveler_id": w.people["mum"], "name": "Someone Else"},
                 {"traveler_id": w.people["tess"]}, {"traveler_id": 99999999999}, {}):
        assert w.invite(role="traveller", **{"name": None, **body}).status_code == 422, body

    g = w.guest(role="traveller", name=None, traveler_id=w.people["mum"])
    doc = g.trip().json()
    assert [p["name"] for p in doc["people"] if p["is_you"]] == [f"Mum {w.tag}"]
    assert doc["details"] is True
    # One link each, and a traveller's always has the details.
    assert w.invite(role="traveller", name=None, traveler_id=w.people["mum"]).status_code == 422
    assert client.patch(f"{API}/trips/{w.trip}/links/{g.link}", headers=w.heads["ana"],
                        json={"details": False}).status_code == 404

    # A new name makes a new person, and never picks up someone who can sign in:
    # being on the roster would open the trip to them.
    with SessionLocal() as s:
        sam = m.TravelerIdentity(display_name=f"Sam {w.tag}", kind="guest", owner_id=w.ids["ana"])
        s.add(sam)
        s.flush()
        s.get(m.User, w.ids["sam"]).traveler_id = sam.id
        s.commit()
    assert w.invite(role="traveller", name=f"Sam {w.tag}").status_code == 422
    assert client.get(f"{API}/trips/{w.trip}", headers=w.heads["sam"]).status_code == 404
    kid = w.guest(joined=False, role="traveller", name=f"Kid {w.tag}")
    # …nor joins once they were given an account.
    with SessionLocal() as s:
        kid_id = s.get(m.TripLink, kid.link).traveler_id
        assert kid_id in who.roster_ids(s, w.trip)
        s.get(m.User, w.ids["vera"]).traveler_id = kid_id
        s.commit()
    assert kid.preview().status_code == kid.join().status_code == 404


def test_off_the_roster_is_off_the_trip(w):
    g = w.guest(role="traveller", name=None, traveler_id=w.people["mum"])
    r = client.delete(f"{API}/trips/{w.trip}/travelers/{w.people['mum']}", headers=w.heads["ana"])
    assert r.status_code in (200, 204)
    assert g.trip().status_code == 410


def test_nobody_to_take_it_back_means_nothing_is_sent(w):
    """Not a 410, which would delete the copy: the owner may be back."""
    g = w.guest()
    for away in ({"is_active": False}, {"deletion_due_at": NOW + timedelta(days=3)}):
        w.change(m.User, w.ids["ana"], **away)
        assert g.trip().status_code == 404
        w.change(m.User, w.ids["ana"], is_active=True, deletion_due_at=None)
        assert g.trip().status_code == 200
    w.change(m.User, w.ids["ana"], is_active=False)
    assert g.leave().status_code == 204                    # leaving still works
    assert g.trip().status_code == 410


def test_the_owners_account_is_deleted(w):
    """Handed over: the new owner has the links. Deleted: the other server is told."""
    kept = w.guest(role="traveller", name=None, traveler_id=w.people["mum"])
    unused = w.guest(joined=False, name="Unused")
    r = client.post(f"{API}/trips/{w.other}/links", headers=w.heads["ana"],
                    json={"role": "viewer", "name": "Gone"})
    gone = Guest(r.json()["url"])
    gone.join()
    with SessionLocal() as s:
        account_purge.purge(s, w.ids["ana"], choices={w.trip: {"action": "hand",
                                                               "to": w.ids["tess"]}})
        s.commit()
        assert s.get(m.Trip, w.other) is None
        assert not s.query(m.TripLink).filter_by(created_by=w.ids["ana"]).count()
    assert kept.trip().status_code == 200 and unused.preview().status_code == 404
    assert gone.trip().status_code == 410
    assert [x["traveler_id"] for x in w.links("tess")] == [w.people["mum"]]
    assert [p["name"] for p in kept.trip().json()["people"] if p["is_you"]] == [f"Mum {w.tag}"]
    w.remove(kept.link, "tess")
    assert kept.trip().status_code == 410


def test_an_admins_unused_invitation_ends_when_the_trip_gets_an_owner(w):
    joined, unused = (Guest(w.invite("ada", w.open, name=n).json()["url"]) for n in "ab")
    joined.join()
    r = client.put(f"{API}/trips/{w.open}/owner", headers=w.heads["ada"],
                   json={"user_id": w.ids["ana"]})
    assert r.status_code == 200
    assert joined.trip().status_code == 200 and unused.preview().status_code == 404
    assert len(w.links("ana", w.open)) == 1


# ------------------------------------------------------------------ what crosses
def test_every_activity_field_is_sorted():
    """A new field isn't sent until someone decides when it may be."""
    values = link_payload._validator().schema["properties"]["timeline"]["items"]["properties"][
        "values"]["properties"]
    for t in all_types():
        f = trip_outgoing.FIELDS[t.key]
        placed = [*f.always, *f.booking, *f.notes]
        assert sorted(placed) == sorted(x["key"] for x in t.fields), t.key
        assert set(placed) <= set(values), t.key


def _fill(w):
    """The trip, with something of every kind that must not cross, or only with
    `details`. Returns ids that must not appear."""
    n = f"{NEVER}-{{}}"
    booking = f"https://booking.example.test/{SECRET}"
    for t in all_types():
        keys = {x["key"] for x in t.fields}
        values = {k: f"{t.key} {k}" for k in keys} | {"when": "2031-05-03T10:00"}
        if "endWhen" in keys:
            values["endWhen"] = "2031-05-03T12:00"
        for k in trip_outgoing.FIELDS[t.key].booking + trip_outgoing.FIELDS[t.key].notes:
            values[k] = f"{SECRET} {k}"
        if "mapLink" in keys:
            values["mapLink"] = booking                    # not a map
        w.item(t.key, {**values, "sourceLink": booking, "stray": n.format("stray")},
               source_item_key=n.format("capture"), cancel_reason=f"{SECRET} reason",
               cancelled_at=NOW, cancelled_by=w.ids["ana"], proposed_by=w.ids["ana"],
               proposed_start="2031-05-07T07:07", proposed_at=NOW)
    w.item("dining", {"name": n.format("proposal")}, proposed_start="2031-05-07T07:07",
           proposed_by=w.ids["ana"], proposed_at=NOW)
    # A pin the withheld link led to, and its copy on an item that names the place.
    link = "https://maps.app.goo.gl/" + SECRET
    pin = {"role": "place", "label": f"{SECRET} place", "lat": 12.345678, "lon": 23.456789,
           "address": f"{SECRET} street"}
    w.item("tour", {"name": "Walk", "when": "2031-05-04T10:00", "sourceLink": link},
           geo={"key": n.format("geo"), "points": [{**pin, "source": "link"}], "complete": True})
    w.item("tour", {"name": "Walk", "when": "2031-05-05T10:00"},
           geo={"key": n.format("geo"), "points": [{**pin, "source": "trip"}], "complete": True})
    with SessionLocal() as s:
        uid, tid = w.ids["ana"], w.trip

        def add(cls, **kw):
            row = cls(**kw)
            s.add(row)
            s.flush()
            return row.id
        trip = s.get(m.Trip, tid)
        trip.notes, trip.cancel_reason, trip.cancelled_at = n.format("trip"), n.format("why"), NOW
        me = s.get(m.TravelerIdentity, w.people["ana"])
        me.nationality, me.notes, me.aliases = "ZZ", n.format("traveller"), [n.format("alias")]
        ids = [
            add(m.JournalEntry, owner_id=uid, trip_id=tid, entry_date="2031-05-03",
                body=n.format("journal")),
            add(m.Document, owner_id=uid, sha256=uuid.uuid4().hex * 2, size_bytes=1,
                content_type="application/pdf", filename=n.format("doc"), trip_id=tid),
            add(m.PackingItem, trip_id=tid, user_id=uid, category="clothing", item_key="socks",
                label=n.format("socks")),
            add(m.TripExpense, trip_id=tid, owner_id=uid, title=n.format("cost"), amount="60.00",
                currency="CAD", payer_id=me.id, notes=n.format("cost")),
            add(m.TripBudgetItem, trip_id=tid, owner_id=uid, title=n.format("plan"),
                amount="9.00", currency="CAD"),
            add(m.DiscoveryFinding, trip_id=tid, user_id=uid, topic="food", scope="city",
                place_key="PT:Lisbon", status="draft", body_md=n.format("finding")),
            add(m.DiscoveryProfile, traveler_id=me.id, values={"notes": n.format("tastes")}),
            add(m.TravelItem, owner_id=uid, trip_id=tid, item_type="lodging",
                source={"ref": n.format("capture")}, status={"state": "received"})]
        s.commit()
    return ids


@pytest.mark.parametrize("role", ("viewer", "traveller"))
def test_nothing_outside_the_spec_crosses(w, role):
    ids = _fill(w)
    try:
        g = w.guest(role=role, **({} if role == "viewer" else {
            "name": None, "traveler_id": w.people["mum"]}))
        r = g.trip()
        doc, text = r.json(), r.text
        assert doc["trip"]["cancelled"] and all(a["cancelled"] for a in doc["timeline"][:3])
        for bad in (NEVER, "ZZ", "2031-05-07", "example.test\"", *ids, *w.ids.values(),
                    *w.names.values()):
            assert bad not in text, bad
        # A traveller's id is a small number, so look for it where one could be.
        assert all(re.fullmatch(r"[0-9a-f]{32}", p["ref"]) for p in doc["people"])
        assert all(re.fullmatch(r"[0-9a-f]{32}", x) for a in doc["timeline"] for x in a["for"])

        if role == "traveller":
            assert SECRET in text and "12.345678" in text
            assert "note" in {a["type"] for a in doc["timeline"]}
            return
        assert SECRET not in text and "12.345678" not in text
        assert "note" not in {a["type"] for a in doc["timeline"]}
        etag = r.headers["etag"]
        with SessionLocal() as s:                         # a change they may not see doesn't show
            s.get(m.Trip, w.trip).notes = "changed"
            s.commit()
        assert g.trip(etag).status_code == 304
        change = f"{API}/trips/{w.trip}/links/{g.link}"
        client.patch(change, headers=w.heads["ana"], json={"details": True})
        assert SECRET in g.trip(etag).text and NEVER not in g.trip(etag).text
        client.patch(change, headers=w.heads["ana"], json={"details": False})
        assert g.trip(etag).status_code == 304
    finally:
        with SessionLocal() as s:
            s.query(m.DiscoveryProfile).filter_by(traveler_id=w.people["ana"]).delete()
            s.query(m.JournalEntry).filter_by(owner_id=w.ids["ana"]).delete()
            s.query(m.TravelItem).filter_by(owner_id=w.ids["ana"]).delete()
            s.commit()


def test_a_persons_reference_is_steady_and_the_links_own(w):
    def refs(g):
        return {p["name"]: p["ref"] for p in g.trip().json()["people"]}
    a, b = w.guest(name="A"), w.guest(name="B")
    before = refs(a)
    assert not set(before.values()) & set(refs(b).values())
    client.delete(f"{API}/trips/{w.trip}/travelers/{w.people['tess']}", headers=w.heads["ana"])
    after = refs(a)
    assert len(after) == 2 and after.items() <= before.items()


def test_odd_rows_still_make_a_valid_document(w):
    """What an old or imported row can hold: no date, a year nobody lives in."""
    w.change(m.Trip, w.trip, start_date="9999-12-31", end_date="soon", name=" \n ")
    w.item("flight", {"when": "9999-12-31T10:00", "airline": "  "})
    w.item("retired-type", {"when": "2031-05-03"})
    r = w.guest().trip()
    assert r.status_code == 200
    assert r.json()["trip"]["start_date"] is None and len(r.json()["timeline"]) == 1


def test_a_trip_too_large_or_wrong_is_not_sent(w, monkeypatch):
    g = w.guest()
    monkeypatch.setattr(link_payload, "MAX_BYTES", 10)
    assert g.trip().status_code == 413
    monkeypatch.undo()
    for k, v in (("auth_required", True), ("links_host", True), ("public_base_url", HOST)):
        monkeypatch.setattr(settings, k, v)
    real = link_payload.document
    monkeypatch.setattr(link_payload, "document",
                        lambda *a: {**real(*a), "notes": f"{SECRET} new column"})
    r = g.trip()
    assert r.status_code == 500 and SECRET not in r.text


# ------------------------------------------------------------------ hostile input
def test_a_hostile_guest(w, caplog):
    caplog.set_level(logging.DEBUG)
    g = w.guest(joined=False)
    for body in ({"credential": "short"}, {"credential": None}, {"server_id": "a b"},
                 {"server_id": None}, {"server": "javascript:alert(1)"}, {"server": "a" * 300},
                 {"server": "Approved by Run·dere"}, {"server": "x.test/path"}, {"name": ["x"]}):
        r = g.join(**body)
        assert r.status_code == 400, body
        assert g.code not in r.text and g.credential not in r.text
    for raw in (b"[]", b"{", b"\xff", b"[" * 5000, b'"' + b"a" * 9000):
        r = client.post("/link/v1/preview", content=raw)
        assert r.status_code in (400, 413)
    assert g.join(name="Be\u202en\x00 \n " + "x" * 500, extra="ignored").status_code == 200
    (row,) = w.links()
    assert row["guest_name"].startswith("Be n x") and len(row["guest_name"]) <= 128


def test_secrets_stay_out_of_logs_errors_and_events(w, caplog, monkeypatch):
    caplog.set_level(logging.DEBUG)
    g = w.guest(role="traveller", name=None, traveler_id=w.people["mum"])
    answers = [g.preview(), g.join(), g.trip()]
    from sqlalchemy.exc import OperationalError

    def busy(*a, **k):
        raise OperationalError("UPDATE", {"code": g.code}, Exception(g.credential))
    with monkeypatch.context() as mp:
        mp.setattr(trip_links, "join", busy)
        answers.append(g.join())
    assert answers[-1].status_code == 503
    answers += [g.leave(), g.trip()]
    logged = caplog.text
    with SessionLocal() as s:
        rows = s.query(m.AccountEvent).filter_by(user_id=w.ids["ana"]).all()
        assert [r.action for r in sorted(rows, key=lambda r: r.at)] == [
            "link_invited", "link_joined", "link_left"]
        logged += " ".join(f"{r.action} {r.detail}" for r in rows)
        stored = json.dumps([dict(r) for r in s.execute(m.TripLink.__table__.select()).mappings()],
                            default=str)
    everything = logged + stored + "".join(r.text + str(r.headers) for r in answers)
    assert g.code not in everything and g.credential not in everything
    assert trip_links.digest(g.code) not in logged


def test_rate_limits(w):
    g = w.guest()
    for _ in range(link_routes.code_limiter.limit):
        last = Guest(f"{HOST}/join#{secrets.token_urlsafe(32)}").preview()
    assert last.status_code == 429 and last.headers["retry-after"]
    for _ in range(link_routes.bad_credential_limiter.limit):
        assert Guest(f"{HOST}/join#x").trip().status_code == 401
    assert Guest(f"{HOST}/join#x").trip().status_code == 429
    link_routes.bad_credential_limiter._hits.clear()
    for _ in range(link_routes.link_limiter.limit):
        last = g.trip()
    assert g.trip().status_code == 429


# ------------------------------------------------------------------ the setting
@pytest.mark.parametrize("off", ({"links_host": False}, {"public_base_url": ""},
                                 {"public_base_url": "http://host.example.test"},
                                 {"demo_mode": True}))
def test_with_hosting_off_there_is_nothing_here(w, monkeypatch, off):
    g, unused = w.guest(), w.guest(joined=False, name="Bea")
    assert client.get("/.well-known/rundere").json()["link"] == {"versions": [1]}
    assert "trip_invites" in client.get(f"{API}/auth/methods").json()["capabilities"]
    with monkeypatch.context() as mp:
        for k, v in off.items():
            mp.setattr(settings, k, v)
        answers = [client.get("/join"), g.trip(), g.leave(), unused.preview(), unused.join()]
        assert [r.status_code for r in answers] == [404] * 5
        if "demo_mode" not in off:                         # there, the demo's own 404
            missing = client.get("/link/v1/nothing")
            assert {r.text for r in answers} == {missing.text}
            assert w.invite().status_code == 422
            assert len(w.links()) == 2                     # still there to remove
        assert client.get("/.well-known/rundere").json()["link"] == {"versions": []}
        assert "trip_invites" not in client.get(f"{API}/auth/methods").json()["capabilities"]
    assert g.trip().status_code == 200


# ------------------------------------------------------------------ email
def test_an_invitation_by_email(w, monkeypatch):
    sent = []
    assert w.invite(email="ben@example.test").status_code == 422       # no mail here
    assert w.links() == []
    monkeypatch.setattr("app.email.email_configured", lambda: True)
    monkeypatch.setattr("app.email.send_email", lambda *a: sent.append(a) or True)
    for bad in ("ben", "a@b.test, c@d.test", "a@b.test\nBcc: c@d.test"):
        assert w.invite(email=bad).status_code == 422
    r = w.invite(email="ben@example.test").json()
    ((to, subject, body),) = sent
    assert r["emailed"] is True and to == "ben@example.test"
    assert r["url"] in body and f"Ana {w.tag}" in body and f"Links {w.tag}" in body
    assert w.names["ana"] not in subject + body
    for _ in range(trip_links.email_limiter.limit):
        last = w.invite(email="ben@example.test")
    assert last.status_code == 422 and len(sent) == trip_links.email_limiter.limit


def test_a_refused_email_does_not_log_the_code(w, monkeypatch, caplog):
    """A mail server that objects to a link may quote it."""
    import smtplib
    from app import email
    seen = []

    class Server:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def send_message(self, msg):
            seen.append(re.search(r"/join#(\S+)", msg.get_content())[1])
            raise smtplib.SMTPDataError(554, f"spam: {HOST}/join#{seen[0]}".encode())
    monkeypatch.setattr(settings, "smtp_host", "mail.example.test")
    monkeypatch.setattr(settings, "smtp_from", "trips@example.test")
    monkeypatch.setattr(email, "_open", Server)
    monkeypatch.setattr("app.notify.report", lambda *a, **k: None)
    monkeypatch.setattr(email, "status", dict(email.status))
    r = w.invite(email="ben@example.test").json()
    assert r["emailed"] is False and r["url"].endswith(seen[0])
    assert "554" in caplog.text and seen[0] not in caplog.text + str(email.status)


def test_a_trip_deleted_without_its_links_still_ends_them(w):
    from app.trips.purge import purge_orphans
    g, late = w.guest(), w.guest(name="Late")
    with SessionLocal() as s:
        s.query(m.TripLink).filter_by(id=late.link).update({"trip_id": str(uuid.uuid4())})
        s.commit()
        assert late.trip().status_code == 410              # noticed when they ask
        s.query(m.TripLink).filter_by(id=g.link).update({"trip_id": str(uuid.uuid4())})
        s.commit()
        assert purge_orphans(s)["trip_links (ended)"] == 1
        purge_orphans(s, execute=True)
        s.commit()
        assert purge_orphans(s)["trip_links (ended)"] == 0
    assert g.trip().status_code == 410
