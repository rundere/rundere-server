"""SPEC-14 §3, §6, §7: joining a trip on another server, the guest's side.

The host is `Host`, a small HTTP server on this machine that a test makes say anything,
so what is tested is this server's own network code too. Two real servers talk to each
other in scripts/check_links.py. All data is invented."""
import copy
import json
import logging
import re
import sys
import threading
import time
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from app import (account_deletion, account_purge, archive, authn, link_client, link_payload,  # noqa: E402
                 linked_trips, models as m, netpolicy, scope, secretbox, server_identity)
from app.config import settings  # noqa: E402
from app.db import SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from test_trip_links import _fill, w  # noqa: E402,F401 - `w` is a fixture

m.Base.metadata.create_all(engine)
client = TestClient(app, follow_redirects=False)
CODE = "c" * 43
REF = {"ana": "a" * 32, "me": "b" * 32, "mum": "d" * 32}


def _item(ref, name="Bistro Example", when="2031-05-02T19:00", **kw):
    return {"ref": ref, "type": "dining", "cancelled": False, "cancel_reason": None,
            "values": {"name": name, "when": when}, "geo": None, "for": [], **kw}


class Host:
    """Another server. `answers[(method, path)]` overrides what it says: a status, a
    function of the handler, or bytes."""

    def __init__(self):
        self.id, self.asked, self.answers = str(uuid.uuid4()), [], {}
        self.credentials, self.etag = {}, 1
        self.doc = {
            "version": 1, "server_id": self.id, "role": "viewer", "details": True,
            "trip": {"ref": str(uuid.uuid4()), "name": "Lakes Example",
                     "start_date": "2031-05-01", "end_date": "2031-05-09", "cancelled": False},
            "people": [{"ref": REF["ana"], "name": "Ana Example", "is_you": False},
                       {"ref": REF["me"], "name": "Benji", "is_you": True}],
            "timeline": [_item("one"), _item("two", "Harbour walk", for_=None)]}
        for i in self.doc["timeline"]:
            i.pop("for_", None)
        host = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def say(self, status, body=b"", **headers):
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k.replace("_", "-"), v)
                if status not in (204, 304):
                    self.send_header("Content-Length", str(len(data)))
                self.send_header("Connection", "close")
                self.end_headers()
                if status not in (204, 304):
                    self.wfile.write(data)

            def go(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.body = json.loads(body) if body else {}
                self.credential = (self.headers.get("Authorization") or "")[7:]
                host.asked.append((self.command, self.path, self.credential))
                said = host.answers.get((self.command, self.path))
                if isinstance(said, int):
                    return self.say(said)
                if isinstance(said, bytes):
                    return self.say(200, said)
                if said is not None:
                    return said(self)
                host.answer(self)

            do_GET = do_POST = do_DELETE = go

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.name = f"127.0.0.1:{self.server.server_port}"
        self.url = f"http://{self.name}"

    def invitation(self, code=CODE):
        return f"{self.url}/join#{code}"

    def answer(self, h):
        about = {"version": 1, "server_id": self.doc["server_id"], "role": self.doc["role"],
                 "details": True, "trip": {k: self.doc["trip"][k]
                                           for k in ("name", "start_date", "end_date")}}
        if h.path == "/link/v1/preview":
            return h.say(200, {**about, "invited_by": "Ana Example"})
        if h.path == "/link/v1/join":
            taken = self.credentials.setdefault(h.body["code"], h.body["credential"])
            return h.say(200, about) if taken == h.body["credential"] else h.say(404)
        if h.credential not in self.credentials.values():
            return h.say(401)
        if h.command == "DELETE":
            self.credentials = {k: v for k, v in self.credentials.items() if v != h.credential}
            return h.say(204)
        if h.headers.get("If-None-Match") == f'"{self.etag}"':
            return h.say(304)
        h.say(200, self.doc, ETag=f'"{self.etag}"')

    def change(self, **trip):
        self.doc["trip"].update(trip)
        self.etag += 1

    def count(self, method, path="/link/v1/trip"):
        return sum(1 for a in self.asked if a[:2] == (method, path))

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class Me:
    """Ben, who joins, and Sam, who has nothing to do with it."""

    def __init__(self):
        tag = uuid.uuid4().hex[:6]
        with SessionLocal() as s:
            person = m.TravelerIdentity(display_name=f"Ben {tag}", kind="self")
            s.add(person)
            s.flush()
            ben = m.User(username=f"lt-ben-{tag}", email=f"ben-{tag}@example.test",
                         auth_source="local", traveler_id=person.id)
            sam = m.User(username=f"lt-sam-{tag}", email=f"sam-{tag}@example.test",
                         auth_source="local")
            s.add_all([ben, sam])
            s.commit()
            self.id, self.sam, self.traveler, self.name = ben.id, sam.id, person.id, f"Ben {tag}"
            self.username = ben.username
            self.heads = {u.id: {
                "web": {"cookie": f"{settings.auth_cookie_name}={authn.issue_web_token(u)}"},
                "api": {"authorization": f"Bearer {authn.issue_access_token(u)}"}}
                for u in (ben, sam)}

    def ask(self, method, path, who=None, **kw):
        mine = self.heads[who or self.id]["api" if path.startswith("/api/") else "web"]
        return client.request(method, path, headers={**mine, **kw.pop("headers", {})}, **kw)

    def get(self, path, **kw):
        return self.ask("get", path, **kw)

    def post(self, path, who=None, headers=None, **data):
        return self.ask("post", path, who, headers=headers or {}, data=data)


@pytest.fixture
def host(monkeypatch):
    h = Host()
    monkeypatch.setattr(settings, "integration_allowed_hosts", h.name)
    yield h
    h.close()


@pytest.fixture
def me(monkeypatch, host):
    for k, v in (("auth_required", True), ("auth_cookie_secure", False), ("links_join", True),
                 ("public_base_url", "https://ben.example.test"), ("demo_mode", False),
                 ("secrets_key", "ab" * 32), ("secrets_keys", ""), ("secrets_key_file", "")):
        monkeypatch.setattr(settings, k, v)
    monkeypatch.setattr(linked_trips.ask_limiter, "_hits", {})
    monkeypatch.setattr(linked_trips.refresh_limiter, "_hits", {})
    # What runs beside a request runs in it here, so a test can look right after.
    monkeypatch.setattr(linked_trips, "_submit", lambda fn, *a: fn(*a))
    mine = Me()
    yield mine
    with SessionLocal() as s:
        from app.trips.purge import purge_trip
        for t in s.query(m.Trip).filter(m.Trip.owner_id.in_([mine.id, mine.sam])).all():
            purge_trip(s, t)
        for model in (m.LinkedTrip, m.Origin, m.AccountEvent):
            s.query(model).filter(model.user_id.in_([mine.id, mine.sam])).delete()
        s.query(m.JournalEntry).filter(m.JournalEntry.owner_id == mine.id).delete()
        s.query(m.User).filter(m.User.id.in_([mine.id, mine.sam])).delete()
        s.query(m.TravelerIdentity).filter(m.TravelerIdentity.id == mine.traveler).delete()
        s.commit()


def _join(me, host, code=CODE):
    r = me.post("/trips/join", invitation=host.invitation(code))
    assert r.status_code == 303, r.text
    return r.headers["location"].split("/")[2].split("?")[0]


def _link(trip_id):
    with SessionLocal() as s:
        return s.query(m.LinkedTrip).filter_by(trip_id=trip_id).one_or_none()


def _links(me):
    with SessionLocal() as s:
        return s.query(m.LinkedTrip).filter_by(user_id=me.id).all()


def _items(trip_id):
    with SessionLocal() as s:
        return {a.values["name"]: a for a in s.query(m.TripActivity).filter_by(trip_id=trip_id)}


def _roster(trip_id):
    with SessionLocal() as s:
        return {t.display_name: t for t in s.query(m.TravelerIdentity).join(
            m.TripTraveler, m.TripTraveler.traveler_id == m.TravelerIdentity.id).filter(
            m.TripTraveler.trip_id == trip_id)}


def _refresh(trip_id, **kw):
    return linked_trips.refresh(SessionLocal, _link(trip_id).id, **kw)


def _set(trip_id, **values):
    with SessionLocal() as s:
        s.query(m.LinkedTrip).filter_by(trip_id=trip_id).update(values)
        s.commit()


def _nothing_left(me, *, notices=0):
    with SessionLocal() as s:
        assert not s.query(m.Trip).filter_by(owner_id=me.id).count()
        assert not s.query(m.Origin).filter_by(user_id=me.id).count()
        assert not s.query(m.TravelerIdentity).filter_by(owner_id=me.id).count()
        assert s.query(m.LinkedTrip).filter_by(user_id=me.id).count() == notices


# ------------------------------------------------------------------ joining
def test_preview_join_and_the_copy(me, host):
    page = me.get("/trips/join")
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    assert "Join a trip" in me.get("/trips").text

    seen = me.post("/trips/join/preview", invitation="  " + host.invitation() + "\n")
    assert seen.status_code == 200 and seen.headers["cache-control"] == "no-store"
    # With "no-referrer" a browser's own form post comes with `Origin: null`: refused.
    assert page.headers["referrer-policy"] == seen.headers["referrer-policy"] == "same-origin"
    for said in ("Lakes Example", "Ana Example", host.name, me.name, "ben.example.test"):
        assert said in seen.text
    assert me.username not in seen.text.split("<main")[-1]
    assert not _links(me) and not host.credentials            # looking changes nothing

    trip_id = _join(me, host)
    with SessionLocal() as s:
        trip = s.get(m.Trip, trip_id)
        assert (trip.name, trip.source, trip.owner_id) == ("Lakes Example", "linked", me.id)
        assert (trip.start_date, trip.end_date) == ("2031-05-01", "2031-05-09")
    assert set(_items(trip_id)) == {"Bistro Example", "Harbour walk"}
    people = _roster(trip_id)
    assert set(people) == {"Ana Example", me.name}            # "me" is their own traveller
    assert people[me.name].id == me.traveler and people["Ana Example"].link_id

    page = me.get(f"/trips/{trip_id}").text
    assert "Leave trip" in page and f"From\n  <strong>{host.name}" in page
    assert "Last updated just now" in page and "linked/refresh" not in page
    assert f"On {host.name}" in me.get("/trips").text
    one = me.get(f"/api/v1/trips/{trip_id}").json()["trip"]
    assert (one["hosted_on"], one["my_role"], one["can_edit"]) == (host.name, "viewer", False)
    assert one["refreshed_at"] and one["owner_id"] is None
    assert me.get(f"/trips/{trip_id}", who=me.sam).status_code == 404
    assert "linked_trips" in json.dumps(me.get("/api/v1/auth/methods").json())


def test_the_host_is_told_the_travellers_name_and_never_the_username(me, host):
    told = {}
    host.answers["POST", "/link/v1/join"] = lambda h: (told.update(h.body), host.answer(h))
    _join(me, host)
    assert told.pop("credential") and told.pop("code") == CODE
    assert told == {"name": me.name, "server": "ben.example.test",
                    "server_id": server_identity.server_id()}


def test_joining_again_finds_the_trip(me, host):
    trip_id = _join(me, host)
    r = me.post("/trips/join", invitation=host.invitation())
    assert r.headers["location"] == f"/trips/{trip_id}?joined=already"
    assert "You already joined this trip" in me.get(r.headers["location"]).text
    # Another invitation to the same trip: the one they have stays, and the new
    # credential is given back.
    assert _join(me, host, "e" * 43) == trip_id
    assert len(_links(me)) == 1 and list(host.credentials) == [CODE]


def test_a_lost_answer(me, host):
    def lost(h):                                  # taken by the host, and the line drops
        host.credentials[h.body["code"]] = h.body["credential"]
        h.connection.close()
    host.answers["POST", "/link/v1/join"] = lost
    r = me.post("/trips/join", invitation=host.invitation())
    assert r.status_code == 400 and "use the same" in r.text
    assert _links(me)[0].state == "joining"
    # The code has run out since: the credential alone opens it.
    host.answers["POST", "/link/v1/join"] = 404
    _join(me, host)
    assert len(_links(me)) == 1 and _links(me)[0].state == "ok"


def test_accepted_but_the_trip_did_not_arrive(me, host):
    host.answers["GET", "/link/v1/trip"] = 503
    r = me.post("/trips/join", invitation=host.invitation())
    assert r.status_code == 400 and "hasn't arrived yet" in r.text.replace("&#39;", "'")
    assert "Lakes Example" in me.get("/trips").text           # the notice says it's coming
    assert "Lakes Example" in me.get("/").text
    del host.answers["GET", "/link/v1/trip"]
    with SessionLocal() as s:
        s.query(m.LinkedTrip).filter_by(user_id=me.id).update(
            {"next_at": datetime.now(timezone.utc) - timedelta(minutes=1)})
        s.commit()
    link = _links(me)[0]
    assert linked_trips.refresh(SessionLocal, link.id) == "updated"
    assert _links(me)[0].trip_id


def test_over_before_it_arrived(me, host):
    """The owner stopped sharing between the Join and the trip: nothing is on its way, and
    no copy was deleted."""
    host.answers["GET", "/link/v1/trip"] = 410
    r = me.post("/trips/join", invitation=host.invitation())
    assert r.status_code == 400 and "stopped sharing" in r.text and "arrived yet" not in r.text
    _nothing_left(me)
    # The same, found out by the background round.
    host.answers["GET", "/link/v1/trip"] = 503
    me.post("/trips/join", invitation=host.invitation("n" * 43))
    host.answers["GET", "/link/v1/trip"] = 410
    assert linked_trips.refresh(SessionLocal, _links(me)[0].id) == "ended"
    page = me.get("/trips").text
    assert "no longer shared with you" in page and "arrived here yet" in page
    assert "copy here was deleted" not in page


def test_a_double_click_makes_one_copy(me, host):
    got, gate = [], threading.Barrier(4)

    def click():
        gate.wait()
        got.append(linked_trips.join(SessionLocal, me.id, host.invitation()).trip_id)
    threads = [threading.Thread(target=click) for _ in range(4)]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    assert len(got) == 4 and len(set(got)) == 1
    with SessionLocal() as s:
        assert s.query(m.Trip).filter_by(owner_id=me.id).count() == 1
    assert len(_links(me)) == 1


def test_not_an_invitation(me, host):
    for typed in ("", "hello", host.url, f"{host.url}/join", f"{host.url}/join#short",
                  f"{host.url}/join?x=1#{CODE}", f"{host.url}/other#{CODE}",
                  f"ftp://{host.name}/join#{CODE}", f"http://a@{host.name}/join#{CODE}",
                  f"http://ho st.example/join#{CODE}", f"http://[fe80::1%25eth0]/join#{CODE}",
                  f"file:///etc/passwd#{CODE}", "x" * 5000, f"http://ñ.example/join#{CODE}"):
        for path in ("/trips/join/preview", "/trips/join"):
            r = me.post(path, invitation=typed)
            assert r.status_code == 400 and "look like an invitation" in r.text, typed
    assert not host.asked and not _links(me)


def test_their_own_server(me, host, monkeypatch):
    r = me.post("/trips/join", invitation=f"https://Ben.example.test/join#{CODE}")
    assert "That trip is on this server" in r.text
    host.doc["server_id"] = server_identity.server_id()       # by another address
    for path in ("/trips/join/preview", "/trips/join"):
        assert "That trip is on this server" in me.post(path, invitation=host.invitation()).text
    assert not host.credentials and not _links(me)


def test_a_server_that_says_it_is_another(me, host, monkeypatch):
    _join(me, host)
    other = Host()
    try:
        monkeypatch.setattr(settings, "integration_allowed_hosts", f"{host.name},{other.name}")
        other.doc["server_id"] = host.id
        r = me.post("/trips/join", invitation=other.invitation())
        assert r.status_code == 400 and "says it is the server you know" in r.text
        assert len(_links(me)) == 1
    finally:
        other.close()


def test_an_invitation_that_is_no_good(me, host):
    host.answers["POST", "/link/v1/preview"] = 404
    for path in ("/trips/join/preview", "/trips/join"):
        r = me.post(path, invitation=host.invitation())
        assert r.status_code == 400 and "Ask for a new one" in r.text
    assert not _links(me)


def test_guesses_are_limited(me, host):
    host.answers["POST", "/link/v1/preview"] = 404
    said = [me.post("/trips/join/preview", invitation=host.invitation()).text for _ in range(22)]
    assert "asked other servers a lot" not in said[19] and "asked other servers a lot" in said[20]
    assert host.count("POST", "/link/v1/preview") == 20


def test_only_where_joining_is_on(me, host, monkeypatch):
    trip_id = _join(me, host)
    for key, value in (("links_join", False), ("secrets_key", ""), ("demo_mode", True)):
        with monkeypatch.context() as mp:
            mp.setattr(settings, key, value)
            assert me.get("/trips/join").status_code == 404, key
            assert me.post("/trips/join", invitation=host.invitation()).status_code in (403, 404)
            assert "/trips/join" not in me.get("/trips").text
            before = len(host.asked)
            assert _refresh(trip_id) == "skipped" and linked_trips.run_due(SessionLocal) == 0
            assert len(host.asked) == before
            assert "linked_trips" not in json.dumps(me.get("/api/v1/auth/methods").json())
    # What they joined stays, says so, and can be left.
    monkeypatch.setattr(settings, "links_join", False)
    assert "turned off here" in me.get(f"/trips/{trip_id}").text
    assert me.post(f"/trips/{trip_id}/leave").status_code == 303
    _nothing_left(me)


def test_signed_out_and_from_another_site(me, host):
    assert client.get("/trips/join").status_code in (302, 303, 401)
    assert client.post("/trips/join", data={"invitation": host.invitation()}
                       ).status_code in (302, 303, 401)
    r = me.post("/trips/join", invitation=host.invitation(),
                headers={"origin": "https://evil.example.test"})
    assert r.status_code == 403 and not host.asked


def test_a_connected_assistant_joins_leaves_and_asks_nothing(me, host, monkeypatch):
    """D-292: it may have read somebody's words that say to. An API token the person made
    for their own scripts may."""
    from app import oauth
    trip_id = _join(me, host)
    _set(trip_id, state="refused")
    monkeypatch.setattr(settings, "public_base_url", "https://testserver")
    with SessionLocal() as s:
        ben = s.get(m.User, me.id)
        agent, _ = oauth.register_client(s, name="Agent Example",
                                         redirect_uris=["https://agent.example.test/cb"])
        grant = m.OAuthGrant(client_id=agent.id, user_id=ben.id, token_version=ben.token_version,
                             expires_at=datetime.now(timezone.utc) + timedelta(days=1))
        s.add(grant)
        s.commit()
        tokens = [oauth.issue_access(ben, grant, f"https://testserver{path}")
                  for path in ("", "/mcp")]
        own = oauth.create_pat(s, ben, "script")[1]
    host.asked.clear()
    try:
        for token in tokens:
            head = {"authorization": f"Bearer {token}"}
            for path, data in (
                    ("/trips/join/preview", {"invitation": host.invitation("n" * 43)}),
                    ("/trips/join", {"invitation": host.invitation("n" * 43)}),
                    (f"/trips/{trip_id}/linked/refresh", {"again": "true"}),
                    (f"/trips/{trip_id}/linked/confirm", {"server_id": "x"}),
                    (f"/trips/linked/{_link(trip_id).id}/dismiss", {}),
                    (f"/trips/{trip_id}/leave", {})):
                r = client.post(path, data=data, headers=head)
                assert r.status_code in (401, 403), (path, r.status_code)
        assert not host.asked and _link(trip_id)
        r = client.post(f"/trips/{trip_id}/leave", headers={"authorization": f"Bearer {own}"})
        assert r.status_code == 303 and _link(trip_id) is None
    finally:
        with SessionLocal() as s:
            s.query(m.OAuthGrant).filter_by(user_id=me.id).delete()
            s.query(m.PersonalApiToken).filter_by(user_id=me.id).delete()
            s.query(m.OAuthClient).filter_by(name="Agent Example").delete()
            s.commit()


def test_joining_says_nothing_about_preferences(me, host):
    """D-289: their profile counts on a trip after their yes. On a copy there is nothing
    to plan, so there is no yes, no question, and nobody listed as missing."""
    from app.trips import trip_preferences, who
    with SessionLocal() as s:
        s.add(m.DiscoveryProfile(traveler_id=me.traveler, values={
            "food": {"allergies": ["Peanutsexample"]}}))
        s.commit()
    trip_id = _join(me, host)
    host.change(name="Lakes Renamed")
    _refresh(trip_id)
    try:
        with SessionLocal() as s:
            ben, trip = s.get(m.User, me.id), s.get(m.Trip, trip_id)
            mine = s.get(m.TravelerIdentity, me.traveler)
            assert who.preference_split(s, trip_id) == ([], [])
            assert who.unanswered_trips(s, mine) == set()
            assert who.my_answer(s, trip_id, mine) is None
            assert not who.answer(s, trip_id, ben, True)
            assert trip_preferences.public(s, trip, ben) is None
            assert trip_preferences.combined_values(s, trip_id) is None
            assert not s.query(m.TripTraveler).filter(
                m.TripTraveler.trip_id == trip_id,
                m.TripTraveler.prefs_yes_at.isnot(None) | m.TripTraveler.prefs_no_at.isnot(None)
            ).count()
        pages = [me.get(p).text for p in ("/", f"/trips/{trip_id}", f"/api/v1/trips/{trip_id}")]
        assert not any("Peanutsexample" in p or "Not included" in p for p in pages)
        assert "preferences count" not in pages[0]
        assert all("eanuts" not in json.dumps(a) for a in host.asked)
    finally:
        with SessionLocal() as s:
            s.query(m.DiscoveryProfile).filter_by(traveler_id=me.traveler).delete()
            s.commit()


# ------------------------------------------------------------------ refreshing
def test_a_refresh_changes_rows_in_place(me, host):
    trip_id = _join(me, host)
    before = _items(trip_id)
    host.doc["people"].append({"ref": REF["mum"], "name": "Mum Example", "is_you": False})
    host.doc["timeline"] = [
        _item("one", "Bistro Renamed", "2031-05-03T20:00", **{"for": [REF["mum"]]}),
        _item("three", "Boat trip", cancelled=True, cancel_reason="Storm")]
    host.change(name="Lakes Renamed", start_date="2031-05-02", cancelled=True)
    assert _refresh(trip_id) == "updated"
    now = _items(trip_id)
    assert set(now) == {"Bistro Renamed", "Boat trip"}
    assert now["Bistro Renamed"].id == before["Bistro Example"].id       # the same item
    assert now["Bistro Renamed"].starts_at == "2031-05-03T20:00"
    assert now["Boat trip"].cancelled_at and now["Boat trip"].cancel_reason == "Storm"
    with SessionLocal() as s:
        trip = s.get(m.Trip, trip_id)
        assert trip.name == "Lakes Renamed" and trip.cancelled_at
        tags = s.query(m.TripActivityTraveler).filter(
            m.TripActivityTraveler.activity_id.in_([a.id for a in now.values()])).all()
        assert [t.traveler_id for t in tags] == [_roster(trip_id)["Mum Example"].id]
        assert s.query(m.Origin).filter_by(user_id=me.id, kind="activity").count() == 2

    host.doc["people"].pop()                                  # Mum isn't coming
    host.doc["timeline"][0]["for"] = []
    host.change(cancelled=False)
    assert _refresh(trip_id) == "updated"
    assert set(_roster(trip_id)) == {"Ana Example", me.name}
    with SessionLocal() as s:
        assert not s.query(m.TravelerIdentity).filter_by(display_name="Mum Example").count()
        assert s.get(m.Trip, trip_id).cancelled_at is None
    assert _refresh(trip_id) == "same"


def test_a_pin_the_host_takes_back_goes(me, host):
    """D-292: a host may hold a pin back that it sent before, booking references or not."""
    pin = {"points": [{"role": "place", "lat": 54.4, "lon": -2.9}]}
    host.doc["timeline"] = [_item("one", "Bistro Example", geo=pin)]
    trip_id = _join(me, host)
    assert _items(trip_id)["Bistro Example"].geo["points"][0]["lat"] == 54.4
    host.doc["timeline"] = [_item("one", "Bistro Example")]
    host.doc["timeline"][0].pop("geo", None)
    host.change()
    assert _refresh(trip_id) == "updated"
    assert not _items(trip_id)["Bistro Example"].geo


def test_inviting_someone_of_the_same_name_makes_a_person_of_their_own(me, host, monkeypatch):
    """A name on the copy is the host's: hosting a trip as well must not put that person
    on it, where they would vanish with the link."""
    from app import trip_links
    monkeypatch.setattr(settings, "links_host", True)
    trip_id = _join(me, host)
    theirs = _roster(trip_id)["Ana Example"].id
    with SessionLocal() as s:
        mine = m.Trip(name="Mine Example", owner_id=me.id)
        s.add(mine)
        s.commit()
        link, _ = trip_links.invite(s, s.get(m.User, me.id), mine, role=trip_links.VIEWER,
                                    name="Ana Example")
        s.commit()
        made = s.get(m.TravelerIdentity, link.traveler_id) if link.traveler_id else None
        on_it = {i for (i,) in s.query(m.TripTraveler.traveler_id).filter_by(trip_id=mine.id)}
        assert theirs not in on_it and (made is None or made.link_id is None)
        # The same for a travelling guest, whom the invitation puts on the roster.
        link, _ = trip_links.invite(s, s.get(m.User, me.id), mine, role=trip_links.TRAVELLER,
                                    name="Ana Example")
        s.commit()
        assert link.traveler_id not in (None, theirs)
        new = link.traveler_id
    try:
        assert me.post(f"/trips/{trip_id}/leave").status_code == 303
        with SessionLocal() as s:
            assert s.get(m.TravelerIdentity, new) and not s.get(m.TravelerIdentity, theirs)
    finally:
        with SessionLocal() as s:
            from app.trips.purge import purge_trip
            for t in s.query(m.Trip).filter_by(owner_id=me.id).all():
                purge_trip(s, t)
            s.query(m.TravelerIdentity).filter_by(owner_id=me.id).delete()
            s.commit()


def test_opening_an_old_copy_asks_for_a_new_one(me, host):
    trip_id = _join(me, host)
    old = datetime.now(timezone.utc) - timedelta(minutes=6)
    path, htmx = f"/trips/{trip_id}/linked/refresh", {"hx-request": "true"}
    assert me.post(path, headers=htmx).status_code == 204     # fresh: not even asked
    assert host.count("GET") == 1
    _set(trip_id, tried_at=old, refreshed_at=old)
    page = me.get(f"/trips/{trip_id}").text
    assert f'hx-post="{path}" hx-trigger="load"' in page and "6 minutes ago" in page
    assert me.post(path, headers=htmx).status_code == 204     # asked, and nothing new
    _set(trip_id, tried_at=old)
    host.change(name="Lakes Renamed")
    r = me.post(path, headers=htmx)
    assert r.headers.get("hx-refresh") == "true" and "Lakes Renamed" in me.get("/trips").text
    assert me.post(path, who=me.sam).status_code == 404
    # An app gets the copy at once, and the news the next time.
    _set(trip_id, tried_at=old)
    host.change(name="Lakes Again")
    before = host.count("GET")
    me.get(f"/api/v1/trips/{trip_id}")
    assert host.count("GET") == before + 1
    assert me.get(f"/api/v1/trips/{trip_id}").json()["trip"]["name"] == "Lakes Again"


@pytest.mark.parametrize("status,error", [(404, "paused"), (413, "too_large"), (429, "busy"),
                                          (500, "failed"), (502, "failed"), (418, "failed")])
def test_a_host_in_trouble_keeps_the_copy_and_backs_off(me, host, status, error):
    trip_id = _join(me, host)
    waits = []
    host.answers["GET", "/link/v1/trip"] = status
    for _ in range(5):
        assert _refresh(trip_id) == "failed"
        link = _link(trip_id)
        waits.append(round((linked_trips._aware(link.next_at)
                            - linked_trips._aware(link.tried_at)).total_seconds() / 60))
    assert waits == [15, 60, 360, 1440, 1440]
    assert (link.state, link.last_error, link.failures) == ("unreachable", error, 5)
    assert len(_items(trip_id)) == 2
    page = me.get(f"/trips/{trip_id}").text.replace("&#39;", "'")
    assert f"{host.name} isn't answering." in page and "Try again" in page
    assert "not updating" in me.get("/trips").text
    del host.answers["GET", "/link/v1/trip"]
    assert me.post(f"/trips/{trip_id}/linked/refresh", again="true").status_code == 303
    assert (_link(trip_id).state, _link(trip_id).failures) == ("ok", 0)


@pytest.mark.parametrize("status", [429, 503])
def test_a_host_that_says_when_to_come_back(me, host, status):
    trip_id = _join(me, host)
    for said, seconds in (("7200", 7200), ("999999999", 86400), ("-5", 900), ("soon", 900)):
        _set(trip_id, failures=0)
        host.answers["GET", "/link/v1/trip"] = lambda h, said=said: h.say(status, Retry_After=said)
        assert _refresh(trip_id) == "failed"
        link = _link(trip_id)
        assert (link.next_at - link.tried_at).total_seconds() == seconds
        # Opening the page 10 minutes later doesn't ask, when the host said when to (§6.3).
        link.tried_at -= timedelta(minutes=10)
        assert linked_trips.stale(link) is (status == 503 and not said.isdigit())


def test_the_host_stopped_sharing(me, host):
    trip_id = _join(me, host)
    r = me.ask("post", "/api/v1/journal", json={"body": "The lake was cold", "trip_id": trip_id})
    assert r.status_code in (200, 201)
    assert "The lake was cold" in me.get(f"/trips/{trip_id}").text
    host.answers["GET", "/link/v1/trip"] = 410
    r = me.post(f"/trips/{trip_id}/linked/refresh", again="true",
                headers={"hx-request": "true"})
    assert r.headers["hx-redirect"] == "/trips"
    assert me.get(f"/trips/{trip_id}").status_code == 404
    _nothing_left(me, notices=1)
    with SessionLocal() as s:                                 # their words stay
        entry = s.query(m.JournalEntry).filter_by(owner_id=me.id).one()
        assert entry.body == "The lake was cold" and entry.trip_id is None
    said = me.get("/trips").text
    assert "Lakes Example" in said and "is no longer shared with you" in said
    link = _links(me)[0]
    assert link.credential_ct is None and link.trip_id is None
    assert me.post(f"/trips/linked/{link.id}/dismiss", who=me.sam).status_code == 404
    assert me.post(f"/trips/linked/{link.id}/dismiss").status_code == 303
    assert not _links(me)


def test_the_host_does_not_know_the_link(me, host):
    trip_id = _join(me, host)
    host.answers["GET", "/link/v1/trip"] = 401
    assert _refresh(trip_id) == "refused"
    before = len(host.asked)
    assert _refresh(trip_id) == "skipped" and linked_trips.run_due(SessionLocal) == 0
    assert not linked_trips.stale(_link(trip_id)) and len(host.asked) == before
    assert len(_items(trip_id)) == 2
    page = me.get(f"/trips/{trip_id}").text
    assert "invite you again" in page and "Try again" in page
    # Invited again: the copy they had goes on, with its ids.
    ids = {a.id for a in _items(trip_id).values()}
    del host.answers["GET", "/link/v1/trip"]
    host.credentials.clear()
    assert _join(me, host, "e" * 43) == trip_id
    assert {a.id for a in _items(trip_id).values()} == ids and len(_links(me)) == 1
    assert _link(trip_id).state == "ok"


def test_trying_again_is_counted_and_logged_once(me, host):
    trip_id = _join(me, host)
    host.answers["GET", "/link/v1/trip"] = 401
    before, path = host.count("GET"), f"/trips/{trip_id}/linked/refresh"
    came = [me.post(path, again="true") for _ in range(62)]
    assert [r.status_code for r in came].count(303) == 60 == host.count("GET") - before
    assert came[-1].status_code == 429 and "asked other servers a lot" in came[-1].text
    assert me.post(path, again="true", headers={"hx-request": "true"}).status_code == 204
    # Opening an old copy is one more, on a page and by an app.
    _set(trip_id, state="ok", tried_at=None)
    assert me.post(path, headers={"hx-request": "true"}).status_code == 204
    assert me.get(f"/api/v1/trips/{trip_id}").status_code == 200
    assert host.count("GET") - before == 60
    with SessionLocal() as s:
        assert s.query(m.AccountEvent).filter_by(user_id=me.id, action="link_refused").count() == 1
    # Counted apart from addresses they type (D-293): Join still works.
    look = host.invitation("n" * 43)
    seen = [me.post("/trips/join/preview", invitation=look) for _ in range(20)]
    assert [r.status_code for r in seen].count(200) == 19         # joining was the first
    assert "asked other servers a lot" in seen[-1].text


def test_looking_at_invitations_doesnt_stop_a_trip_refreshing(me, host):
    trip_id = _join(me, host)
    for _ in range(20):
        me.post("/trips/join/preview", invitation=host.invitation("n" * 43))
    before = host.count("GET")
    r = me.post(f"/trips/{trip_id}/linked/refresh", again="true")
    assert r.status_code == 303 and host.count("GET") == before + 1


def test_one_person_asks_two_things_at_once(me, host):
    trips = []
    for c in "hijkl":                                         # each a trip of its own
        host.doc["trip"]["ref"] = str(uuid.uuid4())
        host.doc["people"] = [{"ref": uuid.uuid4().hex, "name": "Ana Example", "is_you": False}]
        host.doc["timeline"] = [_item(uuid.uuid4().hex)]
        trips.append(_join(me, host, c * 43))
    now, most, lock = [0], [0], threading.Lock()

    def slow(h):
        with lock:
            now[0] += 1
            most[0] = max(most[0], now[0])
        time.sleep(0.4)
        with lock:
            now[0] -= 1
        host.answer(h)
    host.answers["GET", "/link/v1/trip"] = host.answers["POST", "/link/v1/preview"] = slow
    came, gate = [], threading.Barrier(8)

    def run(ask):
        gate.wait()
        came.append(ask())
    asks = [lambda t=t: _refresh(t) for t in trips] + [
        lambda: me.post("/trips/join/preview", invitation=host.invitation("n" * 43)).status_code
        for _ in range(3)]
    threads = [threading.Thread(target=run, args=(a,)) for a in asks]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    assert len(came) == 8 and most[0] == 2, came
    assert all(_link(t).claim is None and _link(t).state == "ok" for t in trips)
    assert not linked_trips._asking
    # A new invitation that found no place is as good as before.
    with linked_trips._turn(me.id), linked_trips._turn(me.id):
        r = me.post("/trips/join", invitation=host.invitation("z" * 43))
        assert r.status_code == 400 and "waiting for another server" in r.text
    assert len(_links(me)) == 5


def test_another_server_at_the_same_address(me, host):
    trip_id = _join(me, host)
    ids = {a.id for a in _items(trip_id).values()}
    new = str(uuid.uuid4())
    host.doc["server_id"] = new
    host.change(name="Not yours")
    assert _refresh(trip_id) == "changed"
    assert _link(trip_id).next_at is None and _refresh(trip_id) == "skipped"
    page = me.get(f"/trips/{trip_id}").text
    assert "Lakes Example" in page and "Not yours" not in page and new in page
    me.post(f"/trips/{trip_id}/linked/confirm", server_id=str(uuid.uuid4()))
    assert _link(trip_id).state == "changed"                  # not the one the page showed
    assert me.post(f"/trips/{trip_id}/linked/confirm", who=me.sam,
                   server_id=new).status_code == 404
    assert me.post(f"/trips/{trip_id}/linked/confirm", server_id=new).status_code == 303
    assert _refresh(trip_id) == "updated"
    assert {a.id for a in _items(trip_id).values()} == ids and "Not yours" in me.get("/trips").text


def test_when_the_next_refresh_is(me, host):
    trip_id = _join(me, host)
    today = datetime.now(timezone.utc).date()
    for start, end, hours in ((-1, 3, 1), (6, 9, 1), (20, 25, 6), (-20, -10, 6), (-60, -40, None)):
        host.change(start_date=str(today + timedelta(days=start)),
                    end_date=str(today + timedelta(days=end)))
        assert _refresh(trip_id) == "updated"
        link = _link(trip_id)
        got = link.next_at and round((link.next_at - link.refreshed_at).total_seconds() / 3600)
        assert got == hours, (start, end)


def test_the_background_round(me, host):
    trip_id = _join(me, host)
    assert linked_trips.run_due(SessionLocal) == 0            # not its time yet
    past = datetime.now(timezone.utc) - timedelta(minutes=1)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(linked_trips, "_submit_round", lambda fn, *a: fn(*a))
        _set(trip_id, next_at=past)
        host.change(name="Lakes Renamed")
        assert linked_trips.run_due(SessionLocal) == 1
        assert "Lakes Renamed" in me.get("/trips").text
        with SessionLocal() as s:                             # nobody to refresh it for
            s.get(m.User, me.id).is_active = False
            s.commit()
        _set(trip_id, next_at=past)
        assert linked_trips.run_due(SessionLocal) == 0


def test_a_slow_host_holds_nobody_else_up(me, host, monkeypatch):
    """One host answers late. The round doesn't wait for it, the next one leaves it out,
    and another host's trip is refreshed meanwhile."""
    past, go, other = datetime.now(timezone.utc) - timedelta(minutes=1), threading.Event(), Host()
    trip_id = _join(me, host)
    monkeypatch.setattr(settings, "integration_allowed_hosts", f"{host.name},{other.name}")
    other.doc["people"], other.doc["timeline"] = [], []
    second = _join(me, other)

    def slow(h):
        go.wait(20)
        host.answer(h)
    host.answers["GET", "/link/v1/trip"] = slow
    other.change(name="Second Renamed")
    try:
        _set(trip_id, next_at=past)
        began = time.monotonic()
        assert linked_trips.run_due(SessionLocal) == 1 and time.monotonic() - began < 2
        _set(second, next_at=past)
        assert linked_trips.run_due(SessionLocal) == 1        # not the slow one again
        until = time.monotonic() + 10
        while _link(second).name != "Second Renamed" and time.monotonic() < until:
            time.sleep(0.05)
        assert _link(second).name == "Second Renamed" and _link(trip_id).claim
    finally:
        go.set()
        until = time.monotonic() + 10
        while linked_trips._in_hand and time.monotonic() < until:
            time.sleep(0.05)
        linked_trips.stop()
        linked_trips._stop.clear()
        other.close()
    assert _link(trip_id).claim is None


def test_two_refreshes_at_once(me, host):
    trip_id = _join(me, host)
    came, gate = [], threading.Barrier(6)

    def run():
        gate.wait()
        came.append(_refresh(trip_id))
    host.doc["timeline"] = [_item(f"n{i}", f"Stop {i}") for i in range(40)]
    host.change()
    threads = [threading.Thread(target=run) for _ in range(6)]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    assert came.count("updated") == 1 and set(came) <= {"updated", "skipped", "same"}
    assert len(_items(trip_id)) == 40 and _link(trip_id).claim is None


def test_leaving_while_a_refresh_is_under_way(me, host):
    trip_id = _join(me, host)
    arrived, go = threading.Event(), threading.Event()

    def slow(h):
        arrived.set()
        go.wait(10)
        host.answer(h)
    host.change(name="Too late")
    host.answers["GET", "/link/v1/trip"] = slow
    came, link_id = [], _link(trip_id).id
    t = threading.Thread(target=lambda: came.append(linked_trips.refresh(SessionLocal, link_id)))
    t.start()
    assert arrived.wait(10)
    assert me.post(f"/trips/{trip_id}/leave").status_code == 303
    go.set()
    t.join(20)
    assert came == ["skipped"]
    _nothing_left(me)


def test_a_claim_nobody_gave_back_runs_out(me, host):
    trip_id = _join(me, host)
    now = datetime.now(timezone.utc)
    _set(trip_id, claim="dead", claim_until=now + timedelta(seconds=60))
    assert _refresh(trip_id) == "skipped"
    _set(trip_id, claim="dead", claim_until=now - timedelta(seconds=1))
    assert _refresh(trip_id) == "same"


def test_no_database_connection_waits_for_the_host(me, host):
    trip_id = _join(me, host)
    held = []

    def look(h):
        held.append(engine.pool.checkedout() if hasattr(engine.pool, "checkedout") else 0)
        host.answer(h)
    for key in (("GET", "/link/v1/trip"), ("POST", "/link/v1/preview"), ("POST", "/link/v1/join")):
        host.answers[key] = look
    _set(trip_id, tried_at=None)
    me.post(f"/trips/{trip_id}/linked/refresh")
    host.doc["trip"]["ref"] = str(uuid.uuid4())
    host.doc["timeline"] = host.doc["people"] = []
    me.post("/trips/join/preview", invitation=host.invitation("f" * 43))
    _join(me, host, "f" * 43)
    assert len(held) >= 5 and not any(held)


# ------------------------------------------------------------------ leaving
def test_leaving(me, host):
    trip_id = _join(me, host)
    assert me.post(f"/trips/{trip_id}/leave", who=me.sam).status_code == 404
    assert me.post(f"/trips/{trip_id}/leave").status_code == 303
    assert host.count("DELETE") == 1 and not host.credentials
    _nothing_left(me)
    assert me.post(f"/trips/{trip_id}/leave").status_code == 404
    with SessionLocal() as s:
        events = s.query(m.AccountEvent).filter_by(user_id=me.id).order_by(
            m.AccountEvent.at).all()
        assert [(e.action, e.detail) for e in events] == [
            ("link_accepted", host.name), ("link_departed", host.name)]
        assert s.get(m.TravelerIdentity, me.traveler)         # they themselves stay


def test_leaving_a_host_that_is_gone(me, host):
    trip_id = _join(me, host)
    host.close()
    assert me.post(f"/trips/{trip_id}/leave").status_code == 303
    _nothing_left(me)


def test_leave_only_leaves_linked_trips(me, host):
    with SessionLocal() as s:
        trip = m.Trip(name="My own", owner_id=me.id)
        s.add(trip)
        s.commit()
        own = trip.id
    for path in ("leave", "linked/refresh", "linked/confirm"):
        assert me.post(f"/trips/{own}/{path}").status_code == 404
    assert me.get(f"/trips/{own}").status_code == 200


def test_deleting_the_account(me, host):
    _join(me, host)
    with SessionLocal() as s:
        assert account_deletion.preview(s, s.get(m.User, me.id)) == {"handed": 0, "deleted": 0}
        result = account_purge.purge(s, me.id)
        assert "farewells" not in repr(result)                # they hold the credential
        s.commit()
        linked_trips.say_goodbye(result.farewells)
        assert not s.query(m.LinkedTrip).filter_by(user_id=me.id).count()
        assert not s.query(m.TravelerIdentity).filter_by(owner_id=me.id).count()
        assert not s.query(m.Trip).filter_by(source="linked", owner_id=me.id).count()
    assert not host.credentials


def test_deleting_the_account_while_the_copy_is_written(me, host, monkeypatch):
    """The refresh holds the link and is about to change the items. On Postgres the two
    waited for each other when the deletion took the items first."""
    trip_id = _join(me, host)
    host.doc["timeline"] = [_item("one", "Bistro Renamed"), _item("new", "Boat trip")]
    host.change()
    writing, go, real = threading.Event(), threading.Event(), linked_trips._timeline

    def held(*a):
        writing.set()
        go.wait(10)
        return real(*a)
    monkeypatch.setattr(linked_trips, "_timeline", held)
    came = {}

    def run(name, do):
        try:
            came[name] = do()
        except Exception as ex:
            came[name] = type(ex).__name__

    def delete():
        with SessionLocal() as s:
            account_purge.purge(s, me.id)
            s.commit()
            return "deleted"
    threads = [threading.Thread(target=run, args=("refresh", lambda: _refresh(trip_id))),
               threading.Thread(target=run, args=("delete", delete))]
    threads[0].start()
    assert writing.wait(10)
    threads[1].start()
    time.sleep(0.7)                                           # it is waiting for something
    go.set()
    [t.join(30) for t in threads]
    assert came == {"refresh": "updated", "delete": "deleted"}
    _nothing_left(me)


@pytest.mark.parametrize("path", ["/link/v1/preview", "/link/v1/join", "/link/v1/trip"])
def test_deleting_the_account_during_a_join(me, host, path):
    """Whatever the host is being asked, the deletion leaves nothing and nothing comes
    after it."""
    def meanwhile(h):
        with SessionLocal() as s:
            account_purge.purge(s, me.id)
            s.commit()
        host.answer(h)
    host.answers["GET" if path.endswith("trip") else "POST", path] = meanwhile
    with pytest.raises(linked_trips.Refused):
        linked_trips.join(SessionLocal, me.id, host.invitation())
    _nothing_left(me)
    host.answers.clear()
    with pytest.raises(linked_trips.Refused):                 # nor is one begun for nobody
        linked_trips.join(SessionLocal, me.id, host.invitation())
    with SessionLocal() as s, pytest.raises(linked_trips.Refused):
        linked_trips._start(s, me.id, host.url, CODE)
    _nothing_left(me)


# ------------------------------------------------------------------ the credential
def test_the_credential_is_in_no_page_log_or_archive(me, host, caplog, tmp_path):
    caplog.set_level(logging.DEBUG)
    trip_id = _join(me, host)
    credential = host.credentials[CODE]
    host.answers["GET", "/link/v1/trip"] = 500
    _refresh(trip_id)
    host.answers["GET", "/link/v1/trip"] = b'{"version": 1, "secret": "from the host"}'
    _refresh(trip_id)
    with SessionLocal() as s:
        link = s.query(m.LinkedTrip).filter_by(trip_id=trip_id).one()
        stored = link.credential_ct
        assert credential not in stored and CODE not in json.dumps(
            [str(getattr(link, c.name)) for c in m.LinkedTrip.__table__.columns])
        archive.build(s, s.get(m.User, me.id), tmp_path / "a.zip")
    pages = "".join(me.get(p).text for p in (
        "/trips", "/", f"/trips/{trip_id}", f"/api/v1/trips/{trip_id}", "/settings", "/account"))
    with zipfile.ZipFile(tmp_path / "a.zip") as z:
        saved = "".join(z.read(n).decode("utf-8", "replace") for n in z.namelist())
    assert "Lakes Example" not in saved                       # the host's to export
    pages += saved
    for secret in (credential, stored, CODE, "from the host"):
        assert secret not in pages and secret not in caplog.text
    # Only the host it belongs to ever got it.
    assert {a[2] for a in host.asked if a[0] == "GET"} == {credential}


def test_the_key_changes_and_the_key_is_lost(me, host, monkeypatch):
    trip_id = _join(me, host)
    monkeypatch.setattr(settings, "secrets_key", "")
    monkeypatch.setattr(settings, "secrets_keys", f"v2:{'cd' * 32},v1:{'ab' * 32}")
    old = _link(trip_id).credential_ct
    with SessionLocal() as s:
        assert linked_trips.rotate(s, "v2") == 1
        s.commit()
        assert linked_trips.rotate(s, "v2") == 0
    assert _link(trip_id).credential_ct != old and _refresh(trip_id) == "same"
    monkeypatch.setattr(settings, "secrets_keys", f"v3:{'ef' * 32}")
    assert _refresh(trip_id) == "skipped"
    assert me.get(f"/trips/{trip_id}").status_code == 200
    assert me.post(f"/trips/{trip_id}/leave").status_code == 303
    _nothing_left(me)


def test_a_credential_belongs_to_its_row(me, host):
    trip_id = _join(me, host)
    link = _link(trip_id)
    link.id = str(uuid.uuid4())
    with pytest.raises(secretbox.SecretError):
        secretbox.decrypt(link.credential_ct, linked_trips._aad(link))


def test_tidy(me, host):
    trip_id = _join(me, host)
    long_ago = datetime.now(timezone.utc) - timedelta(days=60)
    with SessionLocal() as s:
        s.add_all([
            m.LinkedTrip(user_id=me.id, host_url=host.url, state="ended", tried_at=long_ago),
            m.LinkedTrip(user_id=me.id, host_url=host.url, state="ended",
                         tried_at=datetime.now(timezone.utc)),
            m.LinkedTrip(user_id=me.id, host_url=host.url, state="joining",
                         created_at=long_ago)])
        s.commit()
        linked_trips.tidy(s)
    assert sorted(x.state for x in _links(me)) == ["ended", "ok"] and _link(trip_id)


# ------------------------------------------------------------------ a hostile host
def _bad(host, doc=None, **kw):
    host.answers["GET", "/link/v1/trip"] = (
        json.dumps(doc).encode() if isinstance(doc, dict) else doc)


@pytest.mark.parametrize("name,body", [
    ("not json", b"<html>hello</html>"), ("empty", b""), ("a list", b"[]"),
    ("not text", b"\xff\xfe\x00"), ("deep", b"[" * 200_000), ("nan", b'{"version": NaN}'),
    ("nul", b'{"version": 1, "x": "\\u0000"}'), ("half a pair", b'{"x": "\\ud800"}'),
    ("a key twice", b'{"version": 1, "version": 1}'), ("infinity", b'{"x": 1e999}'),
    ("no fields", b"{}"), ("version", b'{"version": 2}')])
def test_an_answer_that_is_not_a_trip(me, host, name, body):
    trip_id = _join(me, host)
    _bad(host, body)
    assert _refresh(trip_id) == "failed"
    assert _link(trip_id).last_error in ("bad_answer", "newer") and len(_items(trip_id)) == 2


def _broken(change):
    def make(doc):
        change(doc)
        return doc
    return make


@pytest.mark.parametrize("change", [
    lambda d: d.update(people="Ana"), lambda d: d.update(timeline={"a": 1}),
    lambda d: d.update(role="owner"), lambda d: d.update(role=None),
    lambda d: d.update(version=True), lambda d: d.update(version="1"),
    lambda d: d["trip"].pop("ref"), lambda d: d["trip"].update(ref="../../etc"),
    lambda d: d["trip"].update(ref=["x"]), lambda d: d["people"][0].update(ref="A" * 32),
    lambda d: d["people"].append("Ana"), lambda d: d["timeline"].append(None),
    lambda d: d["timeline"][0].update(ref=7), lambda d: d["timeline"][0].update(values=[1]),
    lambda d: d["timeline"][0].update(geo={"points": "x"}), lambda d: d.update(server_id="x" * 99),
    lambda d: d["timeline"][0].update(geo={"points": [
        {"role": "via", "lat": 1, "lon": 2}] * 51}),
    lambda d: d.update(timeline=[_item(f"n{i}") for i in range(2001)]),
    lambda d: d.update(people=[{"ref": f"{i:032x}", "name": "N"} for i in range(201)]),
])
def test_a_document_that_does_not_fit(me, host, change):
    trip_id = _join(me, host)
    doc = copy.deepcopy(host.doc)
    change(doc)
    _bad(host, doc)
    assert _refresh(trip_id) == "failed"
    assert len(_items(trip_id)) == 2


def test_only_known_fields_and_plain_text_are_kept(me, host):
    trip_id = _join(me, host)
    d = host.doc
    d["evil"] = d["trip"]["owner_id"] = d["people"][0]["email"] = "stray"
    d["trip"]["name"] = "Lakes\x07\u202e<script>alert(1)</script>" + "x" * 500
    d["trip"]["start_date"], d["trip"]["end_date"] = "0001-01-01", "2031-02-31"
    d["people"][0]["name"] = "A\nna" + "y" * 500
    d["people"].append({**d["people"][0], "name": "Twice"})
    d["people"].append({"ref": REF["mum"], "name": "Second you", "is_you": True})
    pin = {"role": "place", "label": "L", "lat": 1, "lon": 2, "source": "link", "address": None}
    d["timeline"] = [
        _item("one", **{"for": ["zzz", REF["ana"]], "trip_id": "x", "owner_id": "x",
                        "proposed_start": "2031-01-01", "travel_item_id": "x",
                        "geo": {"points": [pin], "complete": True, "route": None, "x": 1}}),
        _item("one", "The same reference again"),
        {**_item("links", "Links"), "values": {
            "name": "Links", "when": "tomorrow", "mapLink": "javascript:alert(1)",
            "sourceLink": "javascript:alert(2)", "stray": "x", "address": {"a": 1},
            "notes": 5}},
        {**_item("future"), "type": "teleport"},
        _item("far", "Far away", geo={"points": [{**pin, "lat": 95}]}),
    ]
    host.change()
    assert _refresh(trip_id) == "updated"
    items = _items(trip_id)
    assert set(items) == {"Bistro Example", "Links", "Far away"}
    one = items["Bistro Example"]
    assert one.proposed_start is None and one.geo["points"][0]["lat"] == 1
    assert set(items["Links"].values) == {"name"} and items["Links"].starts_at == ""
    assert items["Far away"].geo is None
    with SessionLocal() as s:
        trip = s.get(m.Trip, trip_id)
        assert trip.name.startswith("Lakes<script>") and len(trip.name) == 200
        assert (trip.start_date, trip.end_date) == (None, None) and trip.owner_id == me.id
    assert len(_roster(trip_id)) == 3 and max(map(len, _roster(trip_id))) <= 128
    for path in (f"/trips/{trip_id}", "/trips", "/", f"/trips/{trip_id}/map",
                 f"/trips/{trip_id}/timeline.pdf", f"/api/v1/trips/{trip_id}"):
        r = me.get(path)
        assert r.status_code in (200, 404), path
        assert b"<script>alert(1)" not in r.content or path.startswith("/api/")
        assert b"javascript:alert" not in r.content


def test_unseen_characters_go_and_the_ones_writing_needs_stay():
    gone = [0x61C, 0x200B, 0x200E, 0x200F, 0x202E, 0x2061, 0x2062, 0x2063, 0x2064, 0x2066,
            0x206F, 0xFEFF, 0xE0041, 0xE0100, 0xE01EF]
    assert link_client._text("a" + "".join(map(chr, gone)) + "b", 100) == "ab"
    for kept in ("\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645",      # Persian, with its joiner
                 "\U0001f468\u200d\U0001f469\u200d\U0001f467", "\u2764\ufe0f", "\u0915\u094d\u200d\u0937"):
        assert link_client._text(kept, 100) == kept


def test_references_only_reach_this_links_copy(me, host):
    """The same host shares two trips. It can't use the one to change the other, nor turn
    one into the other, whatever references it sends."""
    first = _join(me, host)
    mine = {a.id: dict(a.values) for a in _items(first).values()}
    doc_one, ref_one = copy.deepcopy(host.doc), host.doc["trip"]["ref"]
    host.doc = copy.deepcopy(host.doc)
    host.doc["trip"].update(ref=str(uuid.uuid4()), name="Second")
    host.doc["timeline"] = [_item("ten", "Tenth")]
    host.change()
    r = me.post("/trips/join", invitation=host.invitation("e" * 43))
    assert r.status_code == 400                                # the first trip's people
    assert _roster(first)["Ana Example"].display_name == "Ana Example"
    host.doc["people"] = [{"ref": "f" * 32, "name": "Ana Example", "is_you": False}]
    host.change()
    second = _join(me, host, "e" * 43)
    assert second != first

    host.doc["timeline"] = [_item("one", "Taken over"), _item("ten", "Tenth")]
    host.change()
    assert _refresh(second) == "updated"
    assert set(_items(second)) == {"Tenth"} and _link(second).etag is None
    assert {a.id: dict(a.values) for a in _items(first).values()} == mine

    host.doc["trip"]["ref"] = ref_one                          # now it says it is the first
    host.change()
    assert _refresh(second) == "failed" and _link(second).last_error == "bad_answer"
    host.doc["trip"]["ref"] = str(uuid.uuid4())                # and now a third
    host.change()
    assert _refresh(second) == "failed"
    assert set(_items(second)) == {"Tenth"}
    assert {a.id: dict(a.values) for a in _items(first).values()} == mine
    # Local ids as references find nothing here either.
    host.doc = doc_one
    host.doc["timeline"] = [_item(next(iter(mine)), "By local id"), _item("two", "Harbour walk")]
    host.change()
    assert _refresh(first) == "updated" and "Tenth" in _items(second)
    assert set(_items(first)) == {"By local id", "Harbour walk"}


def test_a_redirect_is_not_followed(me, host):
    trip_id = _join(me, host)
    other = Host()
    try:
        for status in (301, 302, 303, 307, 308):
            host.answers["GET", "/link/v1/trip"] = lambda h, s=status: h.say(
                s, Location=f"{other.url}/link/v1/trip")
            assert _refresh(trip_id) == "failed" and _link(trip_id).last_error == "redirect"
        assert not other.asked
    finally:
        other.close()


def test_private_and_plain_http_hosts_need_an_admin(me, host, monkeypatch):
    trip_id = _join(me, host)
    monkeypatch.setattr(settings, "integration_allowed_hosts", "")
    before = len(host.asked)
    assert _refresh(trip_id) == "failed" and _link(trip_id).last_error == "blocked"
    assert "TX_INTEGRATION_ALLOWED_HOSTS" in me.get(f"/trips/{trip_id}").text
    for address in (host.url, host.url.replace("http:", "https:"), "http://example.com",
                    "https://10.0.0.8", "https://169.254.169.254", "https://[::1]",
                    "https://localhost", "https://2130706433"):
        r = me.post("/trips/join", invitation=f"{address}/join#{'g' * 43}")
        assert r.status_code == 400, address
    assert len(host.asked) == before and len(_links(me)) == 1


def test_too_much(me, host, monkeypatch):
    trip_id = _join(me, host)
    monkeypatch.setattr(link_payload, "MAX_BYTES", 50_000)
    sent = []

    def endless(h):
        h.send_response(200)
        h.send_header("Connection", "close")
        h.end_headers()
        try:
            for _ in range(2000):
                h.wfile.write(b" " * 65536)
                sent.append(65536)
        except OSError:
            pass
    host.answers["GET", "/link/v1/trip"] = endless
    assert _refresh(trip_id) == "failed" and _link(trip_id).last_error == "too_large"
    # Small to send and large to hold: refused before it is parsed.
    monkeypatch.setattr(link_payload, "MAX_BYTES", 5 * 1024 * 1024)
    host.answers["GET", "/link/v1/trip"] = b"[" + b"[]," * 700_000 + b"[]]"
    assert _refresh(trip_id) == "failed" and _link(trip_id).last_error == "too_large"
    monkeypatch.setattr(link_payload, "MAX_BYTES", 50_000)
    host.answers["GET", "/link/v1/trip"] = endless
    assert _refresh(trip_id) == "failed"
    time.sleep(0.2)
    assert sum(sent) < 40_000_000                             # hung up on, not read out
    host.answers["GET", "/link/v1/trip"] = lambda h: h.say(200, b"x" * 100,
                                                           Content_Encoding="gzip")
    assert _refresh(trip_id) == "failed" and _link(trip_id).last_error == "bad_answer"


def _crowd(host, items, people, tags):
    """The largest document there is: many items, each for some of many people."""
    refs = [uuid.uuid4().hex for _ in range(people)]
    host.doc["people"] = host.doc["people"][:1] + [
        {"ref": r, "name": f"Guest {i}", "is_you": False} for i, r in enumerate(refs)]
    host.doc["timeline"] = [_item(f"n{i}", f"Stop {i} {uuid.uuid4().hex[:6]}", **{"for": [
        refs[(i + k) % people] for k in range(tags // items)]}) for i in range(items)]
    host.change()


def test_how_many_people_items_can_name(me, host):
    trip_id = _join(me, host)
    _crowd(host, 1000, 60, 6000)
    assert _refresh(trip_id) == "failed" and _link(trip_id).last_error == "too_large"
    assert len(_items(trip_id)) == 2                          # the copy is as it was
    _crowd(host, 1000, 60, 5000)
    assert _refresh(trip_id) == "updated"
    with SessionLocal() as s:
        assert s.query(m.TripActivityTraveler).filter(m.TripActivityTraveler.activity_id.in_(
            [a.id for a in _items(trip_id).values()])).count() == 5000


def test_the_largest_trip_is_written_in_a_few_statements(me, host):
    """SQLite has one writer: whatever a host sends, other people's changes must not wait
    for a statement per item."""
    from sqlalchemy import event
    trip_id, ran = _join(me, host), []

    def note(conn, cursor, statement, *rest):
        ran.append(statement)
    for _ in range(2):                                        # new rows, then all of them again
        _crowd(host, 2000, 190, 4000)
        ran.clear()
        event.listen(engine, "before_cursor_execute", note)
        try:
            assert _refresh(trip_id) == "updated"
        finally:
            event.remove(engine, "before_cursor_execute", note)
        assert len(ran) < 260, len(ran)                       # a person's id each, at most


def test_too_slow(me, host, monkeypatch):
    trip_id = _join(me, host)
    monkeypatch.setattr(link_client, "DEADLINE", 1)

    def drip(h):
        try:
            h.send_response(200)
            h.end_headers()
            for _ in range(100):
                h.wfile.write(b" ")
                h.wfile.flush()
                time.sleep(0.1)
        except OSError:
            pass
    host.answers["GET", "/link/v1/trip"] = drip
    began = time.monotonic()
    assert _refresh(trip_id) == "failed" and time.monotonic() - began < 4
    assert _link(trip_id).last_error == "timeout"


def test_leaving_many_slow_hosts_holds_up_nobody(monkeypatch):
    """Goodbyes go one at a time, apart from what someone else sets off (D-293)."""
    let_go, under_way, most, opened = threading.Event(), [], [], threading.Event()

    def slow(host_url, credential):
        under_way.append(credential)
        most.append(len(under_way))
        let_go.wait(10)
        under_way.remove(credential)
    monkeypatch.setattr(link_client, "leave", slow)
    try:
        linked_trips.say_goodbye([(f"https://h{i}.example.test", f"c{i}") for i in range(12)])
        linked_trips._submit(opened.set)
        assert opened.wait(5)
        let_go.set()
        until = time.monotonic() + 10
        while len(most) < 12 and time.monotonic() < until:
            time.sleep(0.02)
        assert most == [1] * 12
    finally:
        let_go.set()
        linked_trips.stop()
        linked_trips._stop.clear()


@pytest.mark.parametrize("unseen", ["\u00ad", "\u034f", "\u180e", "\u115f", "\u1160", "\u3164",
                                    "\uffa0", "\u2028", "\u2029", "\u200b", "\u202e"])
def test_a_name_has_nothing_unseen_in_it(unseen):
    assert link_client._name(f"An{unseen}a", 50) == "Ana" and link_client._name(unseen * 3, 50) is None


def test_too_slow_before_there_is_a_connection(me, host, monkeypatch):
    """The deadline covers looking the name up and every address behind it."""
    import socket
    trip_id, real = _join(me, host), socket.getaddrinfo
    monkeypatch.setattr(link_client, "DEADLINE", 1)

    def slow_name(*a, **kw):
        time.sleep(6)
        return real(*a, **kw)
    with monkeypatch.context() as mp:
        mp.setattr(socket, "getaddrinfo", slow_name)
        began = time.monotonic()
        assert _refresh(trip_id) == "failed" and time.monotonic() - began < 4
    assert _link(trip_id).last_error == "timeout"

    tried, here = [], threading.get_ident()

    class Dead(socket.socket):
        def connect(self, address):
            if threading.get_ident() == here:        # not the health monitor's, say
                tried.append(self.gettimeout())
                time.sleep(min(self.gettimeout(), 0.4))
            raise TimeoutError("nobody there")
    where = real(*host.name.split(":"), type=socket.SOCK_STREAM)
    with monkeypatch.context() as mp:
        mp.setattr(socket, "getaddrinfo", lambda *a, **kw: where * 50)
        mp.setattr(netpolicy.socket, "socket", Dead)
        began = time.monotonic()
        assert _refresh(trip_id) == "failed" and time.monotonic() - began < 4
        assert 2 <= len(tried) <= 3 and max(tried) <= 1            # never longer than is left
        monkeypatch.setattr(link_client, "DEADLINE", 20)
        tried.clear()
        _refresh(trip_id)
        assert len(tried) == netpolicy.MAX_ADDRESSES
    assert _refresh(trip_id) == "same"


def test_slow_hosts_take_a_few_places_only(me, host, monkeypatch):
    trip_id = _join(me, host)
    monkeypatch.setattr(link_client, "_slots", threading.BoundedSemaphore(1))
    with link_client._slot():
        assert _refresh(trip_id) == "skipped"                 # nobody was asked: no failure
    assert _link(trip_id).failures == 0 and _refresh(trip_id) == "same"


# ------------------------------------------------------------------ the two sides agree
def test_everything_the_host_side_writes_is_kept(w):   # noqa: F811
    """The document the host's code writes, with every type and field there is, comes out
    of the guest's cleaning as it went in. A field added on one side only fails here."""
    _fill(w)
    for details in (True, False):
        g = w.guest(details=details, role="traveller", name=f"Ben {details}")
        doc = g.trip().json()
        assert len({i["type"] for i in doc["timeline"]}) >= 10
        assert link_client.clean(copy.deepcopy(doc)) == doc


def test_scope_says_no_to_everyone(me, host):
    trip_id = _join(me, host)
    with SessionLocal() as s:
        ben, sam, trip = s.get(m.User, me.id), s.get(m.User, me.sam), s.get(m.Trip, trip_id)
        assert scope.trip_role(s, ben, trip) == "viewer" and scope.trip_role(s, sam, trip) is None
        sam.is_admin = ben.is_admin = True
        assert scope.trip_role(s, sam, trip) is None and scope.trip_role(s, ben, trip) == "viewer"
        assert not scope.can_edit_trip(s, ben, trip) and not scope.can_manage_trip(s, ben, trip)
        assert not scope.can_share_trip(ben, trip)
        s.rollback()


def _shares(me, trip_id):
    r = me.get(f"/api/v1/trips/{trip_id}/shares")
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.parametrize("admin", [False, True])
def test_the_apps_sharing_does_not_call_the_person_who_joined_the_owner(me, host, admin):
    trip_id = _join(me, host)
    with SessionLocal() as s:
        s.get(m.User, me.id).is_admin = admin
        s.commit()
    said = _shares(me, trip_id)
    # Not null either: to the apps that is an ownerless trip, and they offer an admin
    # "Make an owner" and "Delete trip" for one.
    assert said["owner"] == f"Someone on {host.name}"
    assert not said["can_share"]
    assert said["shares"] == said["choices"] == said["requests"] == []
    # What they offer is refused all the same.
    assert me.ask("delete", f"/api/v1/trips/{trip_id}").status_code == 403
    assert me.ask("put", f"/api/v1/trips/{trip_id}/owner",
                  json={"user_id": me.id}).status_code == (409 if admin else 403)
    assert 'data-tab="sharing"' not in me.get(f"/trips/{trip_id}").text
    with SessionLocal() as s:                                   # half a copy
        s.query(m.LinkedTrip).filter_by(trip_id=trip_id).delete()
        s.commit()
    assert _shares(me, trip_id)["owner"] == "Someone on another server"


def test_the_apps_sharing_lists_no_manager_who_cannot_see_a_linked_trip(me, host, monkeypatch):
    """Whoever manages the account of the person who joined doesn't see it (§6.2)."""
    trip_id = _join(me, host)
    monkeypatch.setattr(scope, "managers_of", lambda s, owner_id: [s.get(m.User, me.sam)])
    assert _shares(me, trip_id)["managers"] == []


def test_going_back_before_linked_trips_leaves_nothing_of_a_copy(tmp_path):
    import os
    import subprocess

    import sqlalchemy as sa
    url, root = f"sqlite:///{tmp_path}/mig.db", Path(__file__).resolve().parent.parent

    def alembic(*args):
        r = subprocess.run([sys.executable, "-m", "alembic", *args], cwd=root, text=True,
                           env={**os.environ, "TX_DATABASE_URL": url}, capture_output=True)
        assert r.returncode == 0, r.stderr[-2000:]
    alembic("upgrade", "head")
    eng = sa.create_engine(url)
    with sa.orm.Session(eng) as s:
        for tid, source in (("own", "manual"), ("copy", "linked")):
            s.add_all([m.Trip(id=tid, name=tid, source=source, owner_id="u1"),
                       m.TripActivity(id=f"{tid}-a", trip_id=tid, type="tour", values={}),
                       m.TripActivityTraveler(activity_id=f"{tid}-a", traveler_id=1)])
        s.commit()

    def names():
        with eng.connect() as c:
            return c.execute(sa.text("SELECT sql FROM sqlite_master WHERE name = "
                                     "'uq_traveler_identities_owner_name'")).scalar()
    assert "link_id IS NULL AND household_id IS NULL" in names()
    alembic("downgrade", "0068")
    assert names().endswith("WHERE household_id IS NULL")          # as 0068 made it
    with eng.connect() as c:
        for table, column in (("trips", "id"), ("trip_activities", "trip_id"),
                              ("trip_activity_travelers", "activity_id")):
            left = [r[0] for r in c.execute(sa.text(f"SELECT {column} FROM {table}"))]
            assert left in (["own"], ["own-a"]), table
    alembic("upgrade", "head")


def test_the_scripts_keep_the_invitation_to_themselves():
    """It is read from after the "#", put in the form and taken out of the address, and
    nothing is sent before a click."""
    static = Path(__file__).resolve().parent.parent / "app"
    page = (static / "trips/static/join_trip.js").read_text()
    login = (static / "review/static/login_keep.js").read_text()
    for script in (page, login):
        assert "replaceState" in script and "fetch(" not in script and ".submit(" not in script
        assert not re.search(r"localStorage|XMLHttpRequest|sendBeacon|console\.", script)
