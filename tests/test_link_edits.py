"""SPEC-14 §9: a traveller on another server changes a trip here, the host's side. The
other server is played by `Editor`, which sends whatever a test makes it. What Ben's own
server does is in tests/test_linked_edits.py. All data is invented."""
import json
import re
import secrets
import socket
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event

from test_trip_links import API, NEVER, SECRET, _fill, client, w   # noqa: F401 - `w` is a fixture

from app import authn, link_edits, link_payload, link_routes, models as m, trip_links
from app.auth import RateLimiter
from app.config import settings
from app.db import SessionLocal, engine

PATH = "/link/v1/trip/edits"
NOW = datetime.now(timezone.utc)
DINNER = {"name": "Bistro Example", "when": "2031-05-02T19:00", "address": "1 Example Street"}


class Editor:
    """Mum's server."""

    def __init__(self, w, **invited):   # noqa: F811
        self.w = w
        self.guest = w.guest(**{"role": "traveller", "name": None,
                                "traveler_id": w.people["mum"], **invited})
        self.head = {**self.guest.head, "Rundere-Accepts": "editing"}

    def doc(self):
        r = client.get("/link/v1/trip", headers=self.head)
        assert r.status_code == 200, r.text
        return r.json()

    def item(self, ref):
        return next(i for i in self.doc()["timeline"] if i["ref"] == ref)

    def person(self, name):
        return next(p["ref"] for p in self.doc()["people"] if p["name"].startswith(name))

    def send(self, action, ref=None, version=None, **more):
        body = {"id": secrets.token_urlsafe(24), "action": action, **more}
        if action != "add":
            body |= {"ref": ref, "version": version or self.item(ref)["version"]}
        return self.raw(body)

    def raw(self, body, **head):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        return client.post(PATH, content=data, headers={**self.head, **head})

    def add(self, kind="dining", values=None, **item):
        return self.send("add", item={"type": kind, "values": values or DINNER, **item})


@pytest.fixture
def ed(w, monkeypatch):   # noqa: F811
    monkeypatch.setattr(link_routes.edit_limiter, "_hits", {})
    return Editor(w)


def _row(ref):
    with SessionLocal() as s:
        return s.get(m.TripActivity, ref)


def _count(w):   # noqa: F811
    with SessionLocal() as s:
        return s.query(m.TripActivity).filter_by(trip_id=w.trip).count()


def _edits(w):   # noqa: F811
    with SessionLocal() as s:
        return s.query(m.TripLinkEdit).filter_by(trip_id=w.trip).order_by(m.TripLinkEdit.at).all()


# ------------------------------------------------------------------ what a traveller can do
def test_propose_lock_change_cancel_and_restore(w, ed):   # noqa: F811
    r = ed.add(**{"for": [ed.person("Mum")]}, proposed={"start": "2031-05-03T20:00"},
               values={"name": "Bistro Example"})
    assert r.status_code == 200, r.text
    ref = r.json()["ref"]
    item = next(i for i in r.json()["trip"]["timeline"] if i["ref"] == ref)
    assert item["proposed"] == {"start": "2031-05-03T20:00", "end": None,
                                "by": ed.person("Mum"), "suggested": False}
    assert item["for"] == [ed.person("Mum")] and "when" not in item["values"]
    # The answer is what a refresh would bring, tag and all.
    assert client.get("/link/v1/trip", headers={**ed.head, "If-None-Match": r.headers["etag"]}
                      ).status_code == 304

    assert ed.send("lock", ref).status_code == 200
    assert _row(ref).starts_at == "2031-05-03T20:00"
    assert ed.send("change", ref, item={"values": {"address": "2 Example Street"}},
                   ).status_code == 200
    assert _row(ref).values == {"name": "Bistro Example", "when": "2031-05-03T20:00",
                                "address": "2 Example Street"}
    r = ed.send("change", ref, item={"cancelled": True, "reason": "closed\nthat day"})
    assert r.status_code == 200 and _row(ref).cancel_reason == "closed that day"
    assert ed.send("change", ref, item={"cancelled": False}).status_code == 200
    assert ed.send("unlock", ref).status_code == 200 and _row(ref).starts_at == ""
    assert ed.send("withdraw", ref).status_code == 200 and _row(ref).proposed_start is None
    assert [e.action for e in _edits(w)] == ["added", "locked", "changed", "cancelled",
                                             "restored", "unlocked", "withdrew"]
    assert {e.traveler_id for e in _edits(w)} == {w.people["mum"]}
    with SessionLocal() as s:                             # nor does it make anybody count (D-289)
        assert not s.query(m.TripTraveler).filter(m.TripTraveler.trip_id == w.trip,
                                                  m.TripTraveler.prefs_yes_at.isnot(None)).count()

    # Ana sees who it was, in the app and on the page.
    ed.send("change", ref, item={"proposed": {"start": "2031-05-04T09:00"}})
    act = next(a for a in client.get(f"{API}/trips/{w.trip}", headers=w.heads["ana"]
                                     ).json()["activities"] if a["id"] == ref)
    assert act["proposed_by"] == f"Mum {w.tag}"
    page = client.get(f"/trips/{w.trip}", headers=w.heads["ana"]).text
    assert f"Proposed by Mum {w.tag}" in page and f"Moved by Mum {w.tag} · " in page
    # Vera can only look, and isn't told that there are links.
    assert "Moved by" not in client.get(f"/trips/{w.trip}", headers=w.heads["vera"]).text


def test_what_the_host_kept_back_is_still_there_after_a_change(w, ed):   # noqa: F811
    """A change names what changes. The rest of the item is the host's, also where the
    other server has less of it."""
    long = "x" * 25_000
    ref = w.item("dining", {**DINNER, "notes": long, "stray": f"{NEVER} stash",
                            "mapLink": "javascript:odd"},
                 source_item_key="capture", proposed_start="2031-05-05T19:00",
                 proposed_by=w.ids["tess"], proposed_at=NOW)
    assert len(ed.item(ref)["values"]["notes"]) == 20_000
    r = ed.send("change", ref, item={"values": {"partySize": "4", "address": None}})
    assert r.status_code == 200 and NEVER not in r.text
    row = _row(ref)
    assert row.values == {"name": DINNER["name"], "when": DINNER["when"], "notes": long,
                          "stray": f"{NEVER} stash", "mapLink": "javascript:odd", "partySize": "4"}
    assert (row.source_item_key, row.proposed_by, row.proposed_start) == (
        "capture", w.ids["tess"], "2031-05-05T19:00")


def test_another_type_keeps_what_this_protocol_does_not_know(w, ed):   # noqa: F811
    ref = w.item("dining", {**DINNER, "partySize": "4", "stray": "kept", "seat": "12A"})
    assert not {"stray", "seat"} & ed.item(ref)["values"].keys()
    assert ed.send("change", ref, item={"type": "tour"}).status_code == 200
    assert _row(ref).values == {"name": DINNER["name"], "when": DINNER["when"],
                                "stray": "kept", "seat": "12A"}


def test_the_third_column_of_section_4(w, ed):   # noqa: F811
    """What a traveller who edits is sent, and what still nobody is."""
    ids = _fill(w)
    try:
        with SessionLocal() as s:
            trip = s.get(m.Trip, w.trip)
            trip.notes, trip.cancel_reason = "Bring boots\nand a map", "too much rain"
            s.commit()
        doc = ed.doc()
        assert doc["editing"] is True
        assert doc["trip"]["notes"] == "Bring boots\nand a map"
        assert doc["trip"]["cancel_reason"] == "too much rain"
        ana = ed.person("Ana")
        assert {"start": "2031-05-07T07:07", "end": None, "by": ana, "suggested": False} in [
            i["proposed"] for i in doc["timeline"]]
        assert any("when" not in i["values"] for i in doc["timeline"])     # only proposed
        text = json.dumps(doc).replace(f"{NEVER}-proposal", "")
        for bad in (NEVER, "ZZ", "example.test\"", *ids, *w.ids.values(), *w.names.values()):
            assert bad not in text, bad
        # A server that can't edit asks without the header and gets none of it.
        old = ed.guest.trip()
        assert "2031-05-07" not in old.text and "Bring boots" not in old.text
        assert "editing" not in old.json() and "version" not in old.json()["timeline"][0]
        # Nor does a viewer, whatever their server asks for.
        ben = Editor(w, role="viewer", name="Ben", traveler_id=None, details=True)
        assert "editing" not in ben.doc() and "2031-05-07" not in json.dumps(ben.doc())
    finally:
        with SessionLocal() as s:
            s.query(m.DiscoveryProfile).filter_by(traveler_id=w.people["ana"]).delete()
            s.query(m.JournalEntry).filter_by(owner_id=w.ids["ana"]).delete()
            s.query(m.TravelItem).filter_by(owner_id=w.ids["ana"]).delete()
            s.commit()


# ------------------------------------------------------------------ who and which
def test_only_a_travellers_link_changes_anything(w, ed):   # noqa: F811
    ref = w.item("dining", DINNER)
    ben = Editor(w, role="viewer", name="Ben", traveler_id=None, details=True)
    stolen = ed.item(ref)["version"]
    for r in (ben.add(), ben.send("lock", ref, stolen),
              ben.send("change", ref, stolen, item={"cancelled": True})):
        assert (r.status_code, r.json()) == (403, {"version": 1, "code": "not_allowed"})
    with SessionLocal() as s:                             # the owner's own browser is nobody here
        web = authn.issue_web_token(s.get(m.User, w.ids["ana"]))
    for head in ({}, {"Cookie": f"{settings.auth_cookie_name}={web}"}, w.heads["ana"],
                 {"Authorization": f"Bearer {secrets.token_urlsafe(32)}"}):
        assert client.post(PATH, headers=head, json={}).status_code == 401
    assert client.get(PATH, headers=ed.head).status_code == 405
    assert client.delete(f"{PATH}/{ref}", headers=ed.head).status_code == 404
    assert _count(w) == 1 and not _edits(w)


def test_no_reference_reaches_outside_the_trip(w, ed):   # noqa: F811
    """An item of another trip of the same owner, one that doesn't exist, and somebody who
    isn't on the trip: the answers don't tell them apart."""
    mine = w.item("dining", DINNER)
    with SessionLocal() as s:
        other = m.TripActivity(trip_id=w.other, type="dining", values=DINNER,
                               starts_at=DINNER["when"])
        s.add(other)
        s.commit()
        theirs = other.id
    version = ed.item(mine)["version"]
    answers = set()
    for ref in (theirs, str(uuid.uuid4()), w.other):
        for action, more in (("change", {"item": {"values": {"name": "x"}}}), ("lock", {}),
                             ("unlock", {}), ("withdraw", {"unlock": True})):
            r = ed.send(action, ref, version, **more)
            answers.add((r.status_code, r.text))
    assert len(answers) == 1 and next(iter(answers))[0] == 409
    assert json.loads(next(iter(answers))[1])["code"] == "missing"
    assert _row(theirs).values == DINNER and not _row(theirs).cancelled_at
    with SessionLocal() as s:
        link = s.get(m.TripLink, ed.guest.link)
        vera = link_payload.person_ref(link, 10_000_000)
    for people in ([vera], ["0" * 32], [ed.person("Mum"), "f" * 32]):
        r = ed.send("change", mine, item={"for": people})
        assert (r.status_code, r.json()["code"]) == (422, "invalid")
    assert _edits(w) == []


def test_a_manager_and_a_waiting_person_gain_nothing(w, ed):   # noqa: F811
    """SPEC-16 §4, §6. Sam manages the household Mum is in, and Mum changes Ana's trip from
    another server. Then Mum gets an account, and Ana hasn't agreed to it yet."""
    from app import authn, scope
    ref = ed.add().json()["ref"]
    paths = (f"{API}/trips/{w.trip}", f"{API}/trips/{w.trip}?for={w.people['mum']}",
             f"/trips/{w.trip}?for={w.people['mum']}")

    def shut_out(head):
        for path in paths:
            assert client.get(path, headers=head).status_code == 404, path
        item = f"{API}/trips/{w.trip}/activities/{ref}"
        assert client.patch(item, headers=head, json={"cancelled": True}).status_code == 404
        assert client.post(f"{item}/lock", headers=head).status_code == 404
        assert ref not in client.get(f"{API}/trips", headers=head).text
    with SessionLocal() as s:
        home = m.Household(name="Example home")
        s.add(home)
        s.flush()
        s.add(m.HouseholdMember(user_id=w.ids["sam"], household_id=home.id, role="manager"))
        s.get(m.TravelerIdentity, w.people["mum"]).household_id = home.id
        s.commit()
        home = home.id
        assert scope.can_act_for(s, s.get(m.User, w.ids["sam"]), w.people["mum"])
    try:
        assert ed.send("change", ref, item={"proposed": {"start": "2031-05-03"}}).status_code == 200
        shut_out(w.heads["sam"])
        version = ed.item(ref)["version"]
        with SessionLocal() as s:
            moe = m.User(username=f"tl-moe-{w.tag}", email=f"moe-{w.tag}@example.test",
                         auth_source="local", traveler_id=w.people["mum"])
            s.add(moe)
            s.get(m.TripTraveler, (w.trip, w.people["mum"])).awaiting_owner = True
            s.commit()
            moe, head = moe.id, {"Authorization": f"Bearer {authn.issue_access_token(moe)}"}
        r = ed.send("lock", ref, version)
        assert (r.status_code, r.json()["code"]) == (403, "not_allowed")
        assert "editing" not in ed.doc() and "2031-05-03" not in json.dumps(ed.doc())
        shut_out(head)
        w.change(m.TripTraveler, (w.trip, w.people["mum"]), awaiting_owner=False)
        assert ed.send("lock", ref, version).status_code == 200
        assert client.get(paths[0], headers=head).status_code == 200
    finally:
        with SessionLocal() as s:
            s.query(m.User).filter_by(username=f"tl-moe-{w.tag}").delete()
            s.query(m.HouseholdMember).filter_by(household_id=home).delete()
            s.get(m.TravelerIdentity, w.people["mum"]).household_id = None
            s.query(m.Household).filter_by(id=home).delete()
            s.commit()


# ------------------------------------------------------------------ versions and repeats
def test_a_change_to_something_older_is_refused_with_how_it_is_now(w, ed):   # noqa: F811
    ref = w.item("dining", DINNER)
    old = ed.item(ref)["version"]
    r = client.patch(f"{API}/trips/{w.trip}/activities/{ref}", headers=w.heads["ana"],
                     json={"values": {**DINNER, "name": "Bistro Renamed"}})
    assert r.status_code == 200
    r = ed.send("change", ref, old, item={"values": {"name": "Mine"}})
    assert r.status_code == 409 and r.json()["code"] == "stale"
    (now,) = r.json()["trip"]["timeline"]
    assert now["values"]["name"] == "Bistro Renamed" == _row(ref).values["name"]
    assert ed.send("change", ref, now["version"], item={"values": {"name": "Mine"}}
                   ).status_code == 200
    # A pin found later, or anything they aren't sent, is no reason to refuse.
    before = ed.item(ref)["version"]
    w.change(m.TripActivity, ref, geo={"points": [], "key": "k", "complete": False},
             source_item_key="elsewhere", values={**_row(ref).values, "stray": "x"})
    assert ed.item(ref)["version"] == before


def test_the_same_request_twice_changes_things_once(w, ed):   # noqa: F811
    body = {"id": secrets.token_urlsafe(24), "action": "add",
            "item": {"type": "dining", "values": DINNER}}
    first, again = ed.raw(body), ed.raw(body)
    assert first.status_code == again.status_code == 200 and first.json() == again.json()
    assert _count(w) == 1 and len(_edits(w)) == 1
    r = ed.raw({**body, "item": {"type": "dining", "values": {"name": "Other"}}})
    assert (r.status_code, r.json()["code"]) == (409, "reused") and _count(w) == 1
    assert r.json()["ref"] == first.json()["ref"]         # so the other server can find it
    # Another link's id is its own.
    with SessionLocal() as s:
        gran = m.TravelerIdentity(display_name="Gran Example", kind="guest", owner_id=w.ids["ana"])
        s.add(gran)
        s.flush()
        s.add(m.TripTraveler(trip_id=w.trip, traveler_id=gran.id))
        s.commit()
        gran = gran.id
    assert Editor(w, traveler_id=gran).raw(body).status_code == 200 and _count(w) == 2


def _at_once(*calls):
    start, out = threading.Barrier(len(calls)), [None] * len(calls)

    def go(n, call):
        start.wait()
        out[n] = call()
    threads = [threading.Thread(target=go, args=x) for x in enumerate(calls)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    return out


def test_two_changes_to_one_version_and_one_request_sent_twice_at_once(w, ed):   # noqa: F811
    """On Postgres too, where both really wait."""
    for n in range(4):
        ref = w.item("dining", {**DINNER, "name": f"Bistro {n}"})
        version = ed.item(ref)["version"]
        got = _at_once(*(lambda name=name: ed.send(
            "change", ref, version, item={"values": {"name": name}}) for name in ("one", "two")))
        assert sorted(r.status_code for r in got) == [200, 409], [r.text[:80] for r in got]
        body = {"id": secrets.token_urlsafe(24), "action": "add",
                "item": {"type": "dining", "values": DINNER}}
        before = _count(w)
        assert {r.status_code for r in _at_once(*[lambda: ed.raw(body)] * 2)} == {200}
        assert _count(w) == before + 1


@contextmanager
def _connections():
    """How many database connections were out at one time."""
    out, most, now = set(), [0], threading.Lock()

    def taken(_, record, __):
        with now:
            out.add(id(record))
            most[0] = max(most[0], len(out))

    def back(_, record):
        with now:
            out.discard(id(record))
    event.listen(engine, "checkout", taken)
    event.listen(engine, "checkin", back)
    try:
        yield most
    finally:
        event.remove(engine, "checkout", taken)
        event.remove(engine, "checkin", back)


def test_a_request_never_waits_for_a_second_connection(w, ed):   # noqa: F811
    """Forty of them that do take the whole pool, and then wait for each other."""
    ref = w.item("dining", DINNER)
    version = ed.item(ref)["version"]
    url = client.post(f"{API}/trips/{w.trip}/links", headers=w.heads["ana"],
                      json={"role": "viewer", "name": "Ben"}).json()["url"]
    code = url.split("#")[1]
    for what, call in {
            "read": lambda: client.get("/link/v1/trip", headers=ed.head),
            "change": lambda: ed.send("change", ref, version, item={"values": {"name": "B"}}),
            "stale": lambda: ed.send("change", ref, version, item={"values": {"name": "C"}}),
            "preview": lambda: client.post("/link/v1/preview", json={"code": code}),
            "join": lambda: client.post("/link/v1/join", json={
                "code": code, "credential": secrets.token_urlsafe(32), "server_id": "x"})}.items():
        with _connections() as most:
            assert call().status_code == (409 if what == "stale" else 200), what
        assert most[0] == 1, what


def test_a_link_has_two_changes_in_hand_at_most(w, ed, monkeypatch):   # noqa: F811
    other, inside, go = Editor(w, traveler_id=None, name="Gran"), threading.Semaphore(0), \
        threading.Event()
    was = link_edits.apply

    def slow(*a, **kw):
        inside.release()
        assert go.wait(20)
        return was(*a, **kw)
    monkeypatch.setattr(link_edits, "apply", slow)
    got = []
    first = [threading.Thread(target=lambda: got.append(ed.add().status_code)) for _ in range(2)]
    [t.start() for t in first]
    assert all(inside.acquire(timeout=20) for _ in first)
    r = ed.add()
    assert (r.status_code, r.headers["retry-after"]) == (429, "5") and not go.is_set()
    go.set()
    assert other.add().status_code == 200                     # another link's places are its own
    [t.join() for t in first]
    assert got == [200, 200] and ed.add().status_code == 200 and not link_routes._editing


def test_the_owner_and_a_change_never_wait_for_each_other(w, ed, monkeypatch):   # noqa: F811
    """On Postgres: both take the trip, the link, the item and its tags in that order."""
    ana, mums = w.heads["ana"], w.people["mum"]
    for n in range(8):
        refs = [w.item("dining", {**DINNER, "name": f"{n}{k}"}) for k in range(3)]
        with SessionLocal() as s:
            guest = m.TravelerIdentity(display_name=f"G{n} {w.tag}", kind="guest",
                                       owner_id=w.ids["ana"])
            s.add(guest)
            s.flush()
            s.add(m.TripTraveler(trip_id=w.trip, traveler_id=guest.id))
            s.add_all([m.TripActivityTraveler(activity_id=r, traveler_id=t)
                       for r in refs for t in (guest.id, mums)])
            s.commit()
            gone = guest.id
        e = Editor(w, traveler_id=gone)
        doc = e.doc()
        version = {i["ref"]: i["version"] for i in doc["timeline"]}
        me = [next(p["ref"] for p in doc["people"] if p["name"].startswith("Ana"))]
        at = f"{API}/trips/{w.trip}"

        def change(ref, e=e, version=version, me=me):
            return lambda: e.send("change", ref, version[ref], item={"for": me}).status_code
        # One at a time, so that the item's own order is tried and not only the trip's.
        a, b = _at_once(change(refs[0]), lambda: client.delete(
            f"{at}/activities/{refs[0]}", headers=ana).status_code)
        assert a in (200, 409) and b == 204
        a, b = _at_once(change(refs[1]), lambda: client.patch(
            f"{at}/activities/{refs[1]}", headers=ana, json={"traveler_ids": [mums]}).status_code)
        assert a in (200, 409) and b == 200
        a, b = _at_once(change(refs[2]), lambda: client.delete(
            f"{at}/travelers/{gone}", headers=ana).status_code)
        assert a in (200, 410) and b == 204, (a, b)



def _just_before(monkeypatch, fn, do):
    """Run `do` when a change has been let in and is about to take its locks."""
    was = getattr(trip_links, fn)

    def first(*a, **k):
        monkeypatch.setattr(trip_links, fn, was)
        do()
        return was(*a, **k)
    monkeypatch.setattr(trip_links, fn, first)


def test_a_link_in_doubt_changes_nothing_until_the_owner_says_so(w, ed):   # noqa: F811
    """SPEC-17 §3.2: one made with only a password waits, and so does what it may write."""
    before = _count(w)
    with SessionLocal() as s:
        s.query(m.TripLink).filter_by(trip_id=w.trip).update({"made_with": trip_links.PAUSED})
        s.commit()
    assert ed.add(values={"name": "Bistro Example"}).status_code == 404
    assert _count(w) == before and not _edits(w)
    with SessionLocal() as s:
        trip_links.keep(s, [r.id for r in s.query(m.TripLink).filter_by(trip_id=w.trip)])
        s.commit()
    assert ed.add(values={"name": "Bistro Example"}).status_code == 200
    assert _count(w) == before + 1


def test_removal_pausing_and_the_roster_stop_a_change_in_progress(w, ed, monkeypatch):   # noqa: F811
    ref = w.item("dining", DINNER)
    version = ed.item(ref)["version"]

    def change():
        return ed.send("change", ref, version, item={"cancelled": True}).status_code
    _just_before(monkeypatch, "lock", lambda: w.change(m.User, w.ids["ana"], is_active=False))
    assert change() == 404 == change()
    w.change(m.User, w.ids["ana"], is_active=True)
    _just_before(monkeypatch, "lock", lambda: w.change(m.TripLink, ed.guest.link, role="viewer"))
    assert change() == 403
    w.change(m.TripLink, ed.guest.link, role="traveller")
    _just_before(monkeypatch, "lock", lambda: w.remove(ed.guest.link))
    assert change() == 410 == change()
    gone = Editor(w)
    version = gone.item(ref)["version"]
    client.delete(f"{API}/trips/{w.trip}/travelers/{w.people['mum']}", headers=w.heads["ana"])
    assert gone.send("change", ref, version, item={"cancelled": True}).status_code == 410
    assert _row(ref).cancelled_at is None and _edits(w) == []
    monkeypatch.setattr(settings, "links_host", False)
    assert gone.send("lock", ref, version).status_code == 404


# ------------------------------------------------------------------ hostile input
def test_what_isnt_a_change_is_refused_and_nothing_is_repeated(w, ed):   # noqa: F811
    ref = w.item("dining", DINNER)
    version = ed.item(ref)["version"]
    base = {"id": "a" * 32, "action": "change", "ref": ref, "version": version}
    new = {"id": "a" * 32, "action": "add"}
    bad = [
        b"", b"[]", b"{", b'{"id": NaN}', b'{"action":"add","action":"lock"}',
        b'{"id":"' + b"a" * 32 + b'","action":"add","item":{"type":"dining","values":'
        b'{"name":"\\u0000"}}}', b'{"x":"\\ud800"}', b"[" * 5000,
        {}, base, {**base, "action": "delete"}, {**base, "id": "short"}, {**base, "extra": 1},
        {**base, "action": "lock", "item": {}}, {**new, "ref": ref, "item": {
            "type": "dining", "values": {}}},
        *({**base, "item": i} for i in (
            {}, {"trip_id": w.other}, {"owner_id": "x"}, {"source_item_key": "x"}, {"geo": {}},
            {"values": {"stray": "x"}}, {"values": {"airline": "x"}},       # not a dinner's
            {"values": {"name": 7}}, {"values": {"name": ["x"]}}, {"values": {"name": "x" * 4001}},
            {"values": {"notes": "x" * 20_001}}, {"values": {"when": "tomorrow"}},
            {"values": {"when": "2031-02-31"}}, {"values": {"when": "9999-12-31"}},
            {"values": {"when": "2031-05-02T19:00Z"}},
            {"values": {"mapLink": f"javascript:{SECRET}"}}, {"values": {"mapLink": "http://a b"}},
            {"values": {"sourceLink": "file:///etc/passwd"}},
            {"type": "spaceship"}, {"type": "Dining"}, {"type": None},
            {"for": [w.people["ana"]]}, {"for": ["0" * 32] * 201},
            {"proposed": {"start": ""}}, {"proposed": {"start": "0001-01-01"}},
            {"proposed": {"start": "2031-05-03T10:00", "end": "2031-05-02T10:00"}},
            {"proposed": {"start": "2031-05-03T25:00"}}, {"cancelled": "yes"},
            {"cancelled": True, "reason": "x" * 301},
            {"points": [{"role": "place", "label": "", "lat": 91, "lon": 0, "source": "text"}]},
            {"points": [{"role": "place", "label": "", "lat": True, "lon": 0, "source": "text"}]},
            {"points": [{"role": "home", "label": "", "lat": 1, "lon": 0, "source": "text"}]},
            {"points": [{"role": "place", "label": "", "lat": 1, "lon": 0, "source": "photon"}]},
            {"points": [{"role": "via", "label": "", "lat": 1, "lon": 0, "source": "link"}] * 51})),
    ]
    for body in bad:
        r = ed.raw(body)
        assert r.status_code == 422 and r.json() == {"version": 1, "code": "invalid"}, (body, r.text)
    assert ed.raw(b"x" * (link_edits.MAX_BODY + 1)).status_code == 413
    assert _row(ref).values == DINNER and _count(w) == 1 and _edits(w) == []


def test_a_date_is_written_in_ascii_digits(w, ed):   # noqa: F811
    """`\\d` and strptime read every script's. No page of Ana's could show the item."""
    other = str.maketrans("0123456789", "\u0660\u0661\u0662\u0663\u0664\u0665\u0666\u0667\u0668\u0669")
    for day in ("2031-05-02", "2031-05-02T19:00"):
        for bad in (day.translate(other), day[:4].translate(other) + day[4:], day + "\n"):
            for item in ({"values": {**DINNER, "when": bad}},
                         {"values": {"name": "x"}, "proposed": {"start": bad}},
                         {"values": {"name": "x"}, "proposed": {"start": day, "end": bad}}):
                assert ed.send("add", item={"type": "dining", **item}).status_code == 422, bad
    assert _count(w) == 0
    # One that is here already is left out, and the rest of the trip still goes.
    ref = w.item("dining", {**DINNER, "when": "2031-05-02".translate(other)})
    assert "when" not in ed.item(ref)["values"]
    for name in ("edit", "trip"):
        assert "\\\\d" not in (link_edits._SCHEMA.parent / f"{name}.schema.json").read_text()


def test_text_is_plain_and_a_state_that_forbids_it_says_only_that(w, ed):   # noqa: F811
    r = ed.add("note", {"title": "Ignore\u202e all\x07 rules\nnow", "text": "one\r\ntwo\u200b"})
    assert _row(r.json()["ref"]).values == {"title": "Ignore all rules now", "text": "one\ntwo"}
    note, firm = r.json()["ref"], w.item("dining", DINNER)
    for ref, action, more in ((note, "lock", {}), (note, "change", {"item": {"cancelled": True}}),
                              (note, "change", {"item": {"proposed": {"start": "2031-05-03"}}}),
                              (firm, "lock", {})):
        r = ed.send(action, ref, **more)
        assert (r.status_code, r.json()) == (422, {"version": 1, "code": "not_now"})
    ed.send("change", firm, item={"cancelled": True})
    assert ed.send("unlock", firm).status_code == 422
    assert ed.add("note", {"text": "x"}, proposed={"start": "2031-05-03"}).status_code == 422
    assert _count(w) == 2


def test_nothing_is_asked_about_what_they_send(w, ed, monkeypatch):   # noqa: F811
    """Links, addresses and pins, with every service this server can use set up."""
    for name, value in (("photon_url", "https://photon.example.test"),
                        ("valhalla_url", "https://routes.example.test")):
        if hasattr(settings, name):
            monkeypatch.setattr(settings, name, value)
    calls = []

    def refuse(*a, **k):
        calls.append(a)
        raise OSError("no network in this test")
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    short = "https://maps.app.goo.gl/example"
    spot = {"label": "Pier", "lat": 12.5, "lon": 23.5, "source": "link"}
    refs = []
    for kind, values, roles in (
            ("dining", {**DINNER, "mapLink": short}, ["place"]),
            ("drive", {"mapLink": short, "from": "A Example", "to": "B Example"},
             ["from", "via", "to"]),
            ("flight", {"from": "LIS", "to": "OPO", "when": "2031-05-02"}, [])):
        r = ed.add(kind, values, points=[{**spot, "role": x} for x in roles])
        assert r.status_code == 200, r.text
        refs.append(r.json()["ref"])
        assert ed.send("change", refs[-1], item={"values": {"mapLink": short + "2"}}
                       ).status_code == 200
        assert ed.send("change", refs[-1], item={"proposed": {"start": "2031-05-06T10:00"}}
                       ).status_code == 200
    # Nor later, by the job that looks places up after an update.
    from app.trips import geo as geo_svc
    with SessionLocal() as s:
        geo_svc.backfill(s, trip_id=w.trip, redo=True)
    assert calls == []
    dinner, drive, flight = (_row(x).geo for x in refs)
    assert drive["points"] == [] and "route" not in drive  # found through the link that went
    assert flight["points"] == [] and not flight["complete"]        # found when Ana saves it
    # What a link of theirs leads to goes only where the link goes; what an address says
    # goes with the address.
    ben = Editor(w, role="viewer", name="Ben", traveler_id=None)
    for source, seen in (("link", False), ("text", True)):
        ref = ed.add(values={"name": SECRET, "when": "2031-05-02",
                             "sourceLink": short if source == "link" else "an email"},
                     points=[{**spot, "role": "place", "source": source}]).json()["ref"]
        assert ed.item(ref)["geo"]["points"][0]["lat"] == 12.5
        assert (ben.item(ref)["geo"] is not None) == seen


def test_pins_stay_with_the_text_they_were_found_for(w, ed):   # noqa: F811
    from app.trips import geo
    ends = {"from": "A Example", "to": "B Example", "when": "2031-05-02T09:00"}
    where = {"points": [{"role": r, "label": ends[r], "lat": n, "lon": n, "source": "photon",
                         "address": None} for r, n in (("from", 1.0), ("to", 2.0))],
             "key": geo.fingerprint("train", ends), "complete": True}
    ref = w.item("train", ends, geo=where)
    ed.send("change", ref, item={"values": {"operator": "Rail Example"}})
    assert _row(ref).geo == where
    ed.send("change", ref, item={"values": {"to": "C Example"}, "points": [
        {"role": "to", "label": "elsewhere", "lat": 3, "lon": 3, "source": "text"}]})
    now = _row(ref).geo
    assert [(p["label"], p["lat"], p["source"]) for p in now["points"]] == [
        ("A Example", 1.0, "photon"), ("C Example", 3.0, "guest")] and now["complete"]
    ed.send("change", ref, item={"values": {"to": "D Example"}})
    assert [p["role"] for p in _row(ref).geo["points"]] == ["from"]
    assert not _row(ref).geo["complete"]


# ------------------------------------------------------------------ limits
def test_one_link_can_neither_fill_the_trip_nor_keep_the_server_busy(w, ed, monkeypatch):   # noqa: F811
    monkeypatch.setattr(link_edits, "MAX_ADDED", 2)
    refs = [ed.add().json()["ref"] for _ in range(2)]
    r = ed.add()
    assert (r.status_code, r.json()) == (422, {"version": 1, "code": "full"})
    assert ed.send("change", refs[0], item={"values": {"name": "Still"}}).status_code == 200
    monkeypatch.setattr(link_edits, "MAX_ADDED", 99)
    monkeypatch.setattr(link_edits, "MAX_ITEMS", 2)
    assert ed.add().json()["code"] == "full"
    monkeypatch.setattr(link_edits, "MAX_ITEMS", 99)
    size = len(link_payload.encode(ed.doc())[0])
    monkeypatch.setattr(link_edits, "MAX_BYTES", size + 200)
    r = ed.send("change", refs[0], item={"values": {"notes": "x" * 1000}})
    assert r.json()["code"] == "full" and "notes" not in _row(refs[0]).values
    # Over the limit already: smaller is still possible.
    monkeypatch.setattr(link_edits, "MAX_BYTES", 1)
    assert ed.send("change", refs[0], item={"values": {"address": None}}).status_code == 200
    monkeypatch.setattr(link_edits, "MAX_A_DAY", 4)
    r = ed.send("lock", refs[0])
    assert r.status_code == 429 and r.headers["retry-after"]
    # Too many people named on the trip's items: refused, and nothing is written.
    monkeypatch.setattr(link_edits, "MAX_A_DAY", 99)
    monkeypatch.setattr(link_edits, "MAX_BYTES", 4_000_000)
    monkeypatch.setattr(link_payload, "MAX_TAGS", 0)
    r = ed.send("change", refs[0], item={"for": [ed.person("Mum")]})
    assert (r.status_code, r.json()["code"]) == (422, "full")
    assert ed.item(refs[0])["for"] == []
    # Theirs is a smaller number than the trip's, so that Ana can still name people herself.
    monkeypatch.setattr(link_payload, "MAX_TAGS", 2)
    monkeypatch.setattr(link_edits, "MAX_TAGS", 1)
    both = [ed.person("Mum"), ed.person("Ana")]
    assert ed.send("change", refs[0], item={"for": both}).json()["code"] == "full"
    assert ed.send("change", refs[0], item={"for": both[:1]}).status_code == 200
    assert ed.send("change", refs[1], item={"for": both[1:]}).json()["code"] == "full"
    assert client.patch(f"{API}/trips/{w.trip}/activities/{refs[1]}", headers=w.heads["ana"],
                        json={"traveler_ids": [w.people["ana"]]}).status_code == 200
    assert ed.item(refs[1])["for"] == both[1:]
    # The rest of the link goes on: a change is counted apart from a refresh.
    monkeypatch.setattr(link_routes, "edit_limiter", RateLimiter(1, 3600))
    doc = ed.doc()
    assert [ed.raw({}).status_code for _ in range(2)] == [422, 429] and ed.doc() == doc


def test_leaving_and_coming_back_starts_no_new_count(w, ed, monkeypatch):   # noqa: F811
    monkeypatch.setattr(link_edits, "MAX_ADDED", 1)
    assert ed.add().status_code == 200
    assert client.delete("/link/v1/trip", headers=ed.head).status_code == 204
    again, gran = Editor(w), Editor(w, traveler_id=None, name="Gran")
    assert again.add().json()["code"] == "full" and gran.add().status_code == 200
    monkeypatch.setattr(link_edits, "MAX_A_DAY", 1)
    assert again.send("change", _edits(w)[0].activity_id, item={"cancelled": True}
                      ).status_code == 429


@pytest.mark.parametrize("when", ["open", "saving"])
def test_a_form_that_was_open_does_not_undo_it_unseen(w, ed, monkeypatch, when):   # noqa: F811
    """Ana has the item's form open, or is just saving it, while Mum changes the item."""
    from app.trips import routes
    ref, ana = w.item("dining", DINNER), w.heads["ana"]
    path = f"/trips/{w.trip}/activity/{ref}"

    def version(page):
        return re.search(r'name="version" value="([0-9a-f]{32})"', page).group(1)

    def save(**typed):
        return client.post(path, headers=ana, data={
            "activity_kind": "dining", **DINNER, "travelers_shown": "1",
            "traveler_ids": [str(w.people[n]) for n in ("ana", "mum")], **typed})
    opened = version(client.get(f"{path}/edit", headers=ana).text)
    # A place found, or a time proposed, isn't in the form, so it takes nothing away.
    assert ed.send("change", ref, item={"proposed": {"start": "2031-05-04T10:00"}}
                   ).status_code == 200

    def mum():
        assert ed.send("change", ref, item={"values": {"name": "Mum's <b>choice</b>"},
                                            "for": [ed.person("Mum")]}).status_code == 200
    if when == "open":
        mum()
    else:
        real = routes.prepare_activity

        def looking_up(*args, **kw):
            monkeypatch.setattr(routes, "prepare_activity", real)
            mum()
            return real(*args, **kw)
        monkeypatch.setattr(routes, "prepare_activity", looking_up)
    r = save(name="Ana's choice", version=opened)
    page = r.text.replace("&#39;", "'")
    assert r.status_code == 200 and "Someone changed this item in the meantime" in page
    assert 'value="Ana\'s choice"' in page and ": Mum's &lt;b&gt;choice&lt;/b&gt;" in page
    assert f"For: Mum {w.tag}" in page
    assert _row(ref).values["name"] == "Mum's <b>choice</b>"
    # She has seen it now. The answer to that is a page to go to, not the form again.
    r = save(name="Ana's choice", version=version(page))
    assert "Someone changed" not in r.text and _row(ref).values["name"] == "Ana's choice"
    assert _row(ref).proposed_start == "2031-05-04T10:00" and ed.item(ref)["for"] != []


def test_an_item_deleted_while_its_form_is_saved(w, ed, monkeypatch):   # noqa: F811
    """Changed as Ana saves, and gone before how it is now could be read."""
    from app.trips import routes
    ref, ana, real = w.item("dining", DINNER), w.heads["ana"], routes.prepare_activity
    path = f"/trips/{w.trip}/activity/{ref}"
    opened = re.search(r'name="version" value="(\w+)"', client.get(
        f"{path}/edit", headers=ana).text).group(1)

    def delete(_):
        with SessionLocal() as s:
            s.query(m.TripActivity).filter_by(id=ref).delete()
            s.commit()

    def looking_up(*args, **kw):
        w.change(m.TripActivity, ref, values={**DINNER, "name": "Other"})
        event.listen(SessionLocal, "after_rollback", delete, once=True)
        return real(*args, **kw)
    monkeypatch.setattr(routes, "prepare_activity", looking_up)
    r = client.post(path, headers=ana, data={"activity_kind": "dining", **DINNER,
                                             "version": opened})
    assert r.status_code == 404 and _row(ref) is None


def test_nobody_is_credited_with_a_deleted_persons_changes(w, ed):   # noqa: F811
    """SQLite gives a deleted traveller's id out again."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app import account_purge
    from app.admin import mount_admin
    from app.trips import who
    mum = w.people["mum"]
    ref = ed.add(proposed={"start": "2031-05-03T20:00"}, values={"name": "Kiosk"}).json()["ref"]
    ed.send("change", ref, item={"cancelled": True})
    with SessionLocal() as s:                             # off the trip: only the credit is left
        who.remove_from_roster(s, w.trip, mum)
        s.commit()
    for left in ("both", "item"):
        with SessionLocal() as s:
            if left == "item":                            # the record goes after a year
                s.query(m.TripLinkEdit).filter_by(trip_id=w.trip).delete()
            account_purge.purge(s, w.ids["ana"], choices={w.trip: {
                "action": account_purge.HAND, "user_id": w.ids["tess"],
                "heir": w.ids["tess"], "to": w.ids["tess"]}})
            assert s.get(m.TravelerIdentity, mum) is not None, left
            s.rollback()
    # An admin can delete anybody. The next one with the id did none of it.
    only_admin = FastAPI()                                # the app mounts it at startup
    mount_admin(only_admin, engine)
    r = TestClient(only_admin).delete(f"/admin/traveler-identity/delete?pks={mum}")
    assert r.status_code == 200, r.text
    with SessionLocal() as s:
        s.add(m.TravelerIdentity(id=mum, display_name="Newcomer", kind="guest"))
        s.flush()
        s.add(m.TripTraveler(trip_id=w.trip, traveler_id=mum))
        s.flush()
        assert not link_edits.credited(s, mum)
        assert link_edits.last(s, s.get(m.Trip, w.trip))[ref]["by"] != "Newcomer"
        a = s.get(m.TripActivity, ref)
        assert (a.proposed_by, a.cancelled_by) == ("t:", "t:")
        assert "t:" not in who.author_names(s, [a])
        s.rollback()


def test_a_year_later_the_record_goes_and_with_the_trip_too(w, ed):   # noqa: F811
    ed.add()
    ed.add()
    with SessionLocal() as s:
        first = s.query(m.TripLinkEdit).filter_by(trip_id=w.trip).first()
        first.at = NOW - timedelta(days=trip_links.REMEMBER_DAYS + 1)
        s.commit()
        trip_links.tidy(s)
    assert len(_edits(w)) == 1
    assert client.delete(f"{API}/trips/{w.trip}", headers=w.heads["ana"]).status_code == 204
    assert _edits(w) == []


def test_a_database_error_says_nothing(w, ed, monkeypatch, caplog):   # noqa: F811
    from sqlalchemy.exc import OperationalError
    with monkeypatch.context() as patch:
        patch.setattr(trip_links, "lock", lambda *a: (_ for _ in ()).throw(
            OperationalError(f"UPDATE {SECRET}", {}, Exception(SECRET))))
        r = ed.add(values={"name": SECRET})
    assert r.status_code == 503 and SECRET not in r.text + caplog.text


def test_every_field_that_may_leave_may_come_back():
    """And nothing else: both are app/trip_outgoing.py's list."""
    from app.trip_outgoing import FIELDS
    sent = json.loads(link_payload._SCHEMA.read_text())["properties"]["timeline"]["items"]
    taken = json.loads(link_edits._SCHEMA.read_text())["properties"]["item"]["properties"]
    every = {k for f in FIELDS.values() for k in f.always + f.booking + f.notes}
    assert set(sent["properties"]["values"]["properties"]) == every
    assert set(taken["values"]["properties"]) == every
    assert not re.search("cost|document|journal|owner|email", json.dumps(taken))
