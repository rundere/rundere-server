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
from app.trips.routes import preference_questions  # noqa: E402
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
    for limiter in (link_routes.bad_code_limiter, link_routes.bad_credential_limiter,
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
        # SQLite gives a deleted traveller's id to the next new person.
        s.query(m.DiscoveryProfile).filter(
            m.DiscoveryProfile.traveler_id.in_(world.people.values())).delete()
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


def test_a_household_manager_decides_nothing_about_a_members_trip(w):
    """Managing a household opens nobody's trips (SPEC-16)."""
    from app import households
    g = w.guest()
    path = f"{API}/trips/{w.trip}/links"
    with SessionLocal() as s:
        sam = s.get(m.User, w.ids["sam"])
        home = households.create(s, sam, "Home")
        s.add(m.HouseholdMember(household_id=home, user_id=w.ids["ana"], role="member"))
        s.commit()
    try:
        h = w.heads["sam"]
        assert [r.status_code for r in (
            client.get(path, headers=h), w.invite("sam"), w.remove(g.link, "sam"),
            client.get(f"{path}?for={w.people['ana']}", headers=h),
            client.patch(f"{path}/{g.link}", headers=h, json={"details": True}))] == [404] * 5
        assert g.trip().json()["details"] is False
    finally:
        with SessionLocal() as s:
            s.query(m.HouseholdMember).filter_by(household_id=home).delete()
            s.query(m.Household).filter_by(id=home).delete()
            s.commit()


def test_support_access_and_acting_for_someone_give_no_say(w):
    """An admin who may read Ana's trip, and who names her traveller as the one they
    act for, still can't share it."""
    w.change(m.User, w.ids["ana"], share_with_admins=True)
    g, h = w.guest(), w.heads["ada"]
    assert client.get(f"{API}/trips/{w.trip}", headers=h).status_code == 200
    for who_ in ("", f"?for={w.people['ana']}"):
        path = f"{API}/trips/{w.trip}/links"
        web = f"/trips/{w.trip}/links"
        assert [r.status_code for r in (
            client.get(path + who_, headers=h),
            client.post(path + who_, headers=h, json={"role": "viewer", "name": "Eve"}),
            client.patch(f"{path}/{g.link}{who_}", headers=h, json={"details": True}),
            client.delete(f"{path}/{g.link}{who_}", headers=h),
            client.post(web + who_, headers=h, data={"role": "viewer", "name": "Eve"}),
            client.post(f"{web}/{g.link}/remove{who_}", headers=h))] == [403] * 6
    assert g.trip().status_code == 200


def test_a_connected_assistant_cannot_invite(w):
    """It may have read somebody else's words. The apps, a browser and the person's
    own tokens can."""
    g, cookie = w.guest(), settings.auth_cookie_name
    with SessionLocal() as s:
        ana = s.get(m.User, w.ids["ana"])
        agent, _ = oauth.register_client(s, name="Agent",
                                         redirect_uris=["https://a.example.test/cb"])
        tokens = {}
        oauth.ensure_app_client(s)
        for kind, cid in (("agent", agent.id), ("app", oauth.APP_CLIENT_ID)):
            for aud in (HOST, f"{HOST}/mcp"):
                grant = m.OAuthGrant(client_id=cid, user_id=ana.id,
                                     token_version=ana.token_version,
                                     expires_at=NOW + timedelta(days=1))
                s.add(grant)
                s.commit()
                tokens[kind, aud] = oauth.issue_access(ana, grant, aud)
        tokens["personal", ""] = oauth.create_pat(s, ana, "script")[1]
        browser = authn.issue_web_token(ana)
        agent_id = agent.id
    path, web = f"{API}/trips/{w.trip}/links", f"/trips/{w.trip}/links"
    try:
        for (kind, _), token in tokens.items():
            h = {"Authorization": f"Bearer {token}"}
            assert client.get(f"{API}/trips/{w.trip}", headers=h).status_code == 200, kind
            answers = [client.post(path, headers=h, json={"role": "viewer", "name": "Eve"}),
                       client.patch(f"{path}/{g.link}", headers=h, json={"details": True}),
                       client.post(web, headers=h, data={"role": "viewer", "name": "Eve"}),
                       client.post(f"{web}/{g.link}/details", headers=h, data={"details": "1"})]
            assert [r.status_code for r in answers] == (
                [403] * 4 if kind == "agent" else [201, 200, 200, 303]), kind
            if kind == "agent":
                # Nor by sending the person's cookie along.
                assert client.post(path, headers={**h, "Cookie": f"{cookie}={browser}"},
                                   json={"role": "viewer", "name": "Eve"}).status_code == 403
        # No MCP tool either.
        import asyncio

        from app import mcp_server
        names = {t.name for t in asyncio.run(mcp_server.mcp.list_tools())}
        assert names and not [n for n in names if "invite" in n or "share" in n or "link" in n]
    finally:
        with SessionLocal() as s:
            s.query(m.OAuthGrant).filter_by(user_id=w.ids["ana"]).delete()
            s.query(m.PersonalApiToken).filter_by(user_id=w.ids["ana"]).delete()
            s.query(m.OAuthClient).filter_by(id=agent_id).delete()
            s.commit()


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


def test_a_name_two_people_have_is_not_guessed(w):
    """Ana's own Kim, and the household's Kim whom she added (SPEC-16 §6)."""
    name = f"Kim {w.tag}"
    with SessionLocal() as s:
        kims = [m.TravelerIdentity(display_name=name, kind="guest", owner_id=w.ids["ana"],
                                   household_id=h) for h in (None, f"h-{w.tag}")]
        s.add_all(kims)
        s.commit()
        ids = [k.id for k in kims]
    assert w.invite(role="traveller", name=name).status_code == 422
    with SessionLocal() as s:
        assert not s.query(m.TripTraveler).filter(m.TripTraveler.traveler_id.in_(ids)).count()
        s.add_all([m.TripTraveler(trip_id=w.trip, traveler_id=i) for i in ids])
        s.commit()
    assert w.invite(role="traveller", name=name).status_code == 422
    assert w.invite(role="traveller", name=None, traveler_id=ids[1]).status_code == 201


def test_joining_says_nothing_about_preferences(w):
    """D-289: a yes is the person's own, on this server. Mum used to have a login, so
    without one she can't be asked here; Nan is only a name; Tess hasn't answered."""
    with SessionLocal() as s:
        s.get(m.TravelerIdentity, w.people["mum"]).profile_user_id = w.ids["sam"]
        s.add_all([m.DiscoveryProfile(traveler_id=i, values={"food": {"allergies": NEVER}})
                   for i in w.people.values()])
        s.commit()

    def state():
        with SessionLocal() as s:
            rows = s.query(m.TripTraveler).filter_by(trip_id=w.trip).all()
            asked = [n for n in w.ids if preference_questions(
                s, s.get(m.User, w.ids[n]), [s.get(m.Trip, w.trip)])]
            return (tuple([t.display_name for t in side]
                          for side in who.preference_split(s, w.trip)), asked,
                    [r.traveler_id for r in rows if r.prefs_yes_at or r.prefs_no_at])
    before = state()
    assert before == (([], [f"{n} {w.tag}" for n in ("Ana", "Mum", "Tess")]), ["ana", "tess"], [])
    answers = []
    for person in ({"traveler_id": w.people["mum"], "name": None}, {"name": "Nan"}):
        r = w.invite(role="traveller", **person)
        g = Guest(r.json()["url"])
        answers += [r, g.preview(), g.join(), g.trip()]
        assert [a.status_code for a in answers[-4:]] == [201, 200, 200, 200]
    assert state() == before
    answers.append(client.get(f"{API}/trips/{w.trip}/links", headers=w.heads["ana"]))
    for word in (NEVER, "allerg", "prefer", "prefs", "not_included"):
        assert [a.url for a in answers if word in a.text] == [], word
    with SessionLocal() as s:
        s.query(m.DiscoveryProfile).filter(
            m.DiscoveryProfile.traveler_id.in_(w.people.values())).delete()
        s.commit()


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


def test_an_invitation_stops_with_whoever_made_it(w):
    """Ada, an admin, invites to a trip nobody owns."""
    joined, unused = (Guest(w.invite("ada", w.open, name=n).json()["url"]) for n in "ab")
    joined.join()
    for gone in ({"is_admin": False}, {"is_active": False},
                 {"deletion_due_at": NOW + timedelta(days=3)}):
        w.change(m.User, w.ids["ada"], **gone)
        assert unused.preview().status_code == unused.join().status_code == 404, gone
        assert joined.trip().status_code == 200            # the other admins have it
        w.change(m.User, w.ids["ada"], is_admin=True, is_active=True, deletion_due_at=None)
        assert unused.preview().status_code == 200
    with SessionLocal() as s:
        account_purge.purge(s, w.ids["ada"])
        s.commit()
        (row,) = s.query(m.TripLink).filter_by(trip_id=w.open)
        assert row.joined_at and row.created_by is None
    assert unused.preview().status_code == 404 and joined.trip().status_code == 200


def test_a_joined_traveller_who_gets_an_account_keeps_the_link(w):
    g = w.guest(role="traveller", name=None, traveler_id=w.people["mum"])
    w.change(m.User, w.ids["sam"], traveler_id=w.people["mum"])
    assert g.trip().status_code == g.join().status_code == 200
    (row,) = w.links()
    assert row["traveler_id"] == w.people["mum"] and w.remove(row["id"]).status_code == 204
    assert g.trip().status_code == 410


def _at_once(*calls):
    start, out = threading.Barrier(len(calls)), [None] * len(calls)

    def go(i, call):
        start.wait()
        out[i] = call()
    threads = [threading.Thread(target=go, args=x) for x in enumerate(calls)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    return out


def test_the_limit_holds_when_people_are_invited_at_once(w, monkeypatch):
    monkeypatch.setattr(trip_links, "MAX_PER_TRIP", 3)
    for _ in range(4):
        answers = _at_once(*[lambda n=n: w.invite(name=f"P{n}").status_code for n in range(8)])
        assert sorted(answers) == [201] * 3 + [422] * 5 and len(w.links()) == 3
        for row in w.links():
            w.remove(row["id"])


def test_inviting_while_the_trip_gets_an_owner(w):
    """Whichever comes first, no invitation of the admin's is left."""
    give = {"headers": w.heads["ada"], "json": {"user_id": w.ids["ana"]}}
    for _ in range(12):
        asked, given = _at_once(lambda: w.invite("ada", w.open).status_code, lambda: client.put(
            f"{API}/trips/{w.open}/owner", **give).status_code)
        assert given == 200 and asked in (201, 403, 404, 422)
        assert w.links("ana", w.open) == []
        w.change(m.Trip, w.open, owner_id=None)


def test_inviting_to_a_trip_that_is_gone(w):
    with SessionLocal() as s, SessionLocal() as other:
        ana, trip = s.get(m.User, w.ids["ana"]), s.get(m.Trip, w.other)
        s.commit()
        other.query(m.Trip).filter_by(id=w.other).delete()
        other.commit()
        with pytest.raises(trip_links.Refused):
            trip_links.invite(s, ana, trip, role="viewer", name="Ben")
        assert not s.query(m.TripLink).filter_by(trip_id=w.other).count()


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


SPOT = {"lat": 12.345678, "lon": 23.456789}


def _pin(source, **kw):
    return {"key": "k", "complete": True, "points": [
        {**SPOT, "role": "place", "label": "Walk", "source": source}], **kw}


def test_a_copied_pin_stays_hidden_whatever_happens_to_the_first(w):
    """Through the API, while the link is live: the place came from a link the owner
    kept back, and nothing on the second item says so."""
    link = "https://maps.app.goo.gl/" + SECRET
    first = w.item("tour", {"name": "Grandma's cottage", "when": "2031-05-04T10:00",
                            "sourceLink": link}, geo=_pin("link"))
    path, h = f"{API}/trips/{w.trip}/activities", w.heads["ana"]

    def add(type, **values):
        r = client.post(path, headers=h, json={"type": type, "values": values})
        assert r.status_code == 201, r.text
        return r.json()["id"]
    second = add("tour", name="Grandma's cottage", when="2031-05-05T10:00")
    drive = add("drive", **{"from": "Grandma's cottage", "to": "Nowhere", "when": "2031-05-06"})
    with SessionLocal() as s:
        assert [s.get(m.TripActivity, i).geo["points"][0]["source"]
                for i in (second, drive)] == ["trip", "trip"]
    g = w.guest()

    def shown():
        return "12.345678" in g.trip().text
    assert not shown()
    one = f"{path}/{first}"
    for body in ({"cancelled": True}, {"cancelled": False},
                 {"values": {"name": "Grandma's cottage", "when": "2031-05-04T10:00"}},
                 {"values": {"name": "Somewhere else", "when": "2031-05-04T10:00"}},
                 {"type": "note", "values": {"title": "x"}}):
        assert client.patch(one, headers=h, json=body).status_code == 200, body
        assert not shown(), body
    # A copy of the copy is a copy.
    add("dining", name="Grandma's cottage", when="2031-05-07T18:00")
    for gone in (first, second):
        assert client.delete(f"{path}/{gone}", headers=h).status_code == 204
        assert not shown()
    # With details on as well: the place it came from is nowhere in what is sent.
    client.patch(f"{API}/trips/{w.trip}/links/{g.link}", headers=h, json={"details": True})
    assert not shown()
    w.item("tour", {"name": "Cottage", "when": "2031-05-08", "sourceLink": link}, geo=_pin("link"))
    assert len([a for a in g.trip().json()["timeline"] if a["geo"]]) > 1


def test_a_copied_pin_goes_with_one_that_is_sent(w):
    """The same place, found from words the guest has: nothing to hide. Not when the
    item that found it isn't sent."""
    found = w.item("lodging", {"name": "Walk", "when": "2031-05-04"}, geo=_pin("photon"))
    w.item("tour", {"name": "Walk", "when": "2031-05-05"}, geo=_pin("trip"))
    g = w.guest()
    assert [bool(a["geo"]) for a in g.trip().json()["timeline"]] == [True, True]
    w.change(m.TripActivity, found, starts_at="", values={"name": "Walk"},
             proposed_start="2031-05-04T10:00", proposed_at=NOW, proposed_by=w.ids["ana"])
    assert [a["geo"] for a in g.trip().json()["timeline"]] == [None]


def test_a_road_through_a_withheld_stop_is_withheld(w):
    road = {"polyline": None, "distance_km": 4321.5, "duration_minutes": 9, "provider": "osrm"}
    w.item("drive", {"from": "Walk", "to": "Harbour", "when": "2031-05-05"}, geo=_pin(
        "trip", route=road, points=[
            {**SPOT, "role": "from", "label": "Walk", "source": "trip"},
            {"lat": 1.0, "lon": 2.0, "role": "to", "label": "Harbour", "source": "photon"}]))
    text = w.guest().trip().text
    assert "12.345678" not in text and "4321" not in text and '"lat":1.0' in text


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


def test_a_trip_with_too_many_names_on_items_is_not_sent(w, monkeypatch):
    """The guest refuses it too, by the same number (SPEC-14 §4)."""
    item = w.item("dining", {"name": "Bistro Example", "when": "2031-05-03T19:00"})
    g = w.guest()
    with SessionLocal() as s:
        on = [i for (i,) in s.query(m.TripTraveler.traveler_id).filter_by(trip_id=w.trip)]
        s.query(m.TripActivityTraveler).filter_by(activity_id=item).delete()
        s.add_all(m.TripActivityTraveler(activity_id=item, traveler_id=t) for t in on)
        s.commit()
    assert len(on) > 1
    monkeypatch.setattr(link_payload, "MAX_TAGS", 0)
    assert g.trip().json()["timeline"][0]["for"] == []        # all of them is nobody named
    with SessionLocal() as s:
        s.query(m.TripActivityTraveler).filter_by(activity_id=item, traveler_id=on[0]).delete()
        s.commit()
    assert g.trip().status_code == 413
    monkeypatch.setattr(trip_links, "MAX_TAGS", 0)
    with SessionLocal() as s, pytest.raises(trip_links.Refused):
        trip_links.invite(s, None, s.get(m.Trip, w.trip), role="viewer", name="Cleo")


def test_a_trip_too_large_or_wrong_is_not_sent(w, monkeypatch):
    g = w.guest()
    monkeypatch.setattr(link_payload, "MAX_BYTES", 10)
    assert g.trip().status_code == 413
    monkeypatch.undo()
    for k, v in (("auth_required", True), ("links_host", True), ("public_base_url", HOST)):
        monkeypatch.setattr(settings, k, v)
    real = link_payload.document
    monkeypatch.setattr(link_payload, "document",
                        lambda *a, **kw: {**real(*a, **kw), "notes": f"{SECRET} new column"})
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


def test_guessing_is_limited_and_never_locks_a_guest_out(w):
    """Everyone here shares one address, as people behind one router do."""
    g, new = w.guest(), w.guest(joined=False, name="New")

    def wrong():
        return Guest(f"{HOST}/join#{secrets.token_urlsafe(32)}")
    for call, limiter, status in ((lambda: wrong().preview(), link_routes.bad_code_limiter, 404),
                                  (lambda: wrong().join(), link_routes.bad_code_limiter, 404),
                                  (lambda: wrong().trip(), link_routes.bad_credential_limiter,
                                   401)):
        limiter._hits.clear()
        assert {call().status_code for _ in range(limiter.limit)} == {status}
        refused = call()
        assert refused.status_code == 429 and refused.headers["retry-after"]
    assert new.preview().status_code == new.join().status_code == 200
    assert g.trip().status_code == new.trip().status_code == 200
    # One link has its own limit, and leaving another alone.
    for _ in range(link_routes.link_limiter.limit):
        g.trip()
    assert g.trip().status_code == 429 and new.trip().status_code == 200
    w.remove(new.link)
    assert new.trip().status_code == 410


def test_no_limit_by_address_comes_before_the_lookup(w):
    """With every limit there is used up for the address they share, a guest gets in and
    a stranger is refused, for one read of the database."""
    from sqlalchemy import event
    g, new = w.guest(), w.guest(joined=False, name="New")
    for limiter in vars(link_routes).values():
        if isinstance(limiter, link_routes.RateLimiter):
            for _ in range(limiter.limit):
                limiter.record("testclient")
    assert new.preview().status_code == new.join().status_code == 200
    assert g.trip().status_code == new.trip().status_code == 200
    asked = []

    def count(conn, cursor, statement, *_):
        asked.append(statement)
    event.listen(engine, "before_cursor_execute", count)
    try:
        for call in (Guest.preview, Guest.join, Guest.trip, Guest.leave):
            asked.clear()
            assert call(Guest(f"{HOST}/join#{secrets.token_urlsafe(32)}")).status_code == 429
            assert len(asked) == 1 and asked[0].startswith("SELECT"), asked
    finally:
        event.remove(engine, "before_cursor_execute", count)


def test_a_body_that_trickles_in_is_cut_off(monkeypatch):
    """Each piece in time, the whole not."""
    import asyncio

    from fastapi import HTTPException
    monkeypatch.setattr(link_routes, "BODY_SECONDS", 0.1)

    class Slow:
        async def stream(self):
            for _ in range(100):
                await asyncio.sleep(0.02)
                yield b" "
    with pytest.raises(HTTPException) as cut:
        asyncio.run(link_routes._body(Slow()))
    assert cut.value.status_code == 408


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
        answers += [client.request(how, path) for how in ("GET", "POST", "PUT", "OPTIONS")
                    for path in ("/join", "/link/v1/trip", "/link/v1/join", "/link/none")]
        assert {r.headers["cache-control"] for r in answers} == {"no-store"}
        if "demo_mode" not in off:                         # there, the demo's own 404
            assert all(r.headers.get("x-content-type-options") for r in answers)
            assert {(r.status_code, r.text, r.headers.get("allow"), r.headers["cache-control"])
                    for r in answers} == {(404, '{"detail":"Not Found"}', None, "no-store")}
            assert w.invite().status_code == 422
            assert len(w.links()) == 2                     # still there to remove
        assert {r.status_code for r in answers} == {404}
        assert client.get("/.well-known/rundere").json()["link"] == {"versions": []}
        assert "trip_invites" not in client.get(f"{API}/auth/methods").json()["capabilities"]
    assert g.trip().status_code == 200


# ------------------------------------------------------------------ email
def test_no_answer_is_stored_on_the_way(w):
    g = w.guest()
    w.change(m.User, w.ids["ana"], is_active=False)
    away = g.trip()
    w.change(m.User, w.ids["ana"], is_active=True)
    answers = [away, g.trip(), g.trip(g.trip().headers["etag"]), g.join(credential=g.code),
               client.get("/join"), client.put("/link/v1/trip"), client.get("/link/v1/none"),
               client.post("/link/v1/join", content=b"x" * 9000), g.leave(), g.trip()]
    assert [r.status_code for r in answers] == [404, 200, 304, 400, 200, 405, 404, 413, 204, 410]
    assert {r.headers["cache-control"] for r in answers} == {"no-store"}


@pytest.mark.parametrize("name", (
    "Sign in at https://evil.example.test/now", "evil.example.test", "evil\uff0eexample\uff0etest",
    "evil.\u200bexample.\u200btest", "evil\u3002test", "write to eve@example.test",
    "mailto:eve", "//evil", "call +1 (555) 010-9999 now",
    "evil\ua4f8example\ua4f8test", "evil\u06d4test", "evil\u2024test", "evil\uff61test",
    "evil\u00b7test", "evil\u30fbtest", "evil\u0660test", "evil.\u0301test", "evil\u06d4\u0332test",
    "evil.\ufe0ftest", "evil.\u3164test", "evil.\U000e0100test", "h:\u0338/\u0338/x",
    "eve\uff20\u034fhost"))
def test_nothing_to_press_in_an_invitation_but_the_link(w, monkeypatch, name):
    sent = []
    monkeypatch.setattr("app.email.email_configured", lambda: True)
    monkeypatch.setattr("app.email.send_email", lambda *a: sent.append(a) or True)
    w.change(m.Trip, w.trip, name=name)
    w.change(m.TravelerIdentity, w.people["ana"], display_name=name[:128])
    url = w.invite(email="ben@example.test").json()["url"]
    (_, own, about), (_, subject, body) = sent              # Ana is told too (D-287)
    assert own == "Your trip was shared with another server" and "one of your trips" in about
    assert subject == "You're invited to a trip on Run·dere"
    assert body.startswith("Someone invites you to a trip.\n") and url in body


def test_a_long_name_is_cut_and_a_plain_one_kept(w, monkeypatch):
    sent = []
    monkeypatch.setattr("app.email.send_email", lambda *a: sent.append(a) or True)
    w.change(m.TravelerIdentity, w.people["ana"], display_name="Zoë St. Clair")
    link = m.TripLink(created_by=w.ids["ana"])
    for name, shown in (("é" * 5000, "é" * 200),         # longer than Postgres would keep
                        ("Japan: 2031-05-01, day\n 1", "Japan: 2031-05-01, day 1"),
                        ("レオ・ダ・ヴィンチ", "レオ・ダ・ヴィンチ"), ("مايو ٢٠٣١", "مايو ٢٠٣١")):
        with SessionLocal() as s:
            trip_links.send(s, "ben@example.test", m.Trip(name=name), link, "code")
        assert sent.pop()[2].startswith(f'Zoë St. Clair invites you to the trip "{shown}".')


def test_one_plain_address():
    good = ("ben@example.test", "ben.o'x+trips@mail.example.test", "ben@exämple.test")
    bad = ("ben", "@b.test", "a@", "a@test", "a@b..test", "a@.test", "a@b.test.", "a@b@c.test",
           "grp:a@b.test", "a:@b.test", "(x)a@b.test", "a@b.test(x)", "a\\@b.test",
           "a@[192.0.2.1]", "a@[x.y", "=?utf-8?q?x=2C=20eve=40e.test?=@b.test", "a@b.test,c@d.test",
           "a@b.test c", "<a@b.test>", '"a"@b.test', "a@b.test\r\nBcc: c@d.test")
    assert [a for a in good if not trip_links._one_address(a)] == []
    assert [a for a in bad if trip_links._one_address(a)] == []


def test_an_invitation_by_email(w, monkeypatch):
    sent = []
    assert w.invite(email="ben@example.test").status_code == 422       # no mail here
    assert w.links() == []
    monkeypatch.setattr("app.email.email_configured", lambda: True)
    monkeypatch.setattr("app.email.send_email", lambda *a: sent.append(a) or True)
    for bad in ("ben", "a@b.test, c@d.test", "a@b.test\nBcc: c@d.test"):
        assert w.invite(email=bad).status_code == 422
    r = w.invite(email="ben@example.test").json()
    ((to, subject, body),) = [m for m in sent if m[0] == "ben@example.test"]   # Ana is told too
    assert r["emailed"] is True and to == "ben@example.test"
    assert r["url"] in body and f"Ana {w.tag}" in body and f"Links {w.tag}" in body
    assert w.names["ana"] not in subject + body
    for _ in range(trip_links.email_limiter.limit):
        last = w.invite(email="ben@example.test")
    assert last.status_code == 422
    assert len([m for m in sent if m[0] == "ben@example.test"]) == trip_links.email_limiter.limit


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


def test_an_encoded_message_in_a_mail_error_is_masked():
    """A refusal can quote the message as it was sent: base64, or quoted-printable,
    which breaks a long line in two."""
    import base64
    import quopri

    from app import email
    code = secrets.token_urlsafe(32)
    said = f"Open {HOST}/join#{code} now é".encode()
    for sent in (base64.encodebytes(said), quopri.encodestring(b"x" * 20 + b" " + said)):
        shown = email.explain(Exception(554, sent)).replace("=\\n", "").replace("\\n", "")
        assert "554" in shown and code not in shown
        assert code[:20] not in shown and code[-20:] not in shown
        assert base64.b64encode(said).decode()[8:30] not in shown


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
