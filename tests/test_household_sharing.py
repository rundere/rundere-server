"""SPEC-16 §4 (D-300): sharing the trips you make from now on with your household. Each
person's own choice, off by default, for viewing only; what it never shares; and that it
ends with the household and takes nothing else along. All data is invented."""
import re
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import (account_deletion, account_purge, household_sharing, households, oauth, scope,  # noqa: E402
                 trip_file, trip_sharing)
from app import models as m  # noqa: E402
from app.auth import RateLimiter  # noqa: E402
from app.db import SessionLocal, engine  # noqa: E402
from app.trips import who as roster  # noqa: E402
from tests import test_trip_file as files  # noqa: E402
from tests.test_capture_ownership import Person, _flight, _round_trip, s  # noqa: E402, F401
from tests.test_household_second_step import home  # noqa: E402, F401
from tests.test_households import PAGE, World, _err, w  # noqa: E402, F401
from tests.test_second_step import (_access, _all_right, _browser, _enrol, _require,  # noqa: E402
                                    _signed_in, _user, mail)  # noqa: F401

SOON = (datetime.now(timezone.utc) + timedelta(days=30)).date().isoformat()


@pytest.fixture(autouse=True)
def _tidy():
    households._told = RateLimiter(20, 24 * 3600)
    yield
    with SessionLocal() as s_:
        s_.query(m.TripMember).filter(m.TripMember.trip_id.notin_(
            s_.query(m.Trip.id))).delete(synchronize_session=False)
        s_.commit()


# ------------------------------------------------------------------ helpers
def _share(w, who, on="1"):  # noqa: F811
    r = w.post(who, "sharing", on=on)
    assert not _err(r), r.headers["location"]


def _new(w, who, name="Hs trip", start=SOON, end="", **kw):  # noqa: F811
    """A trip `who` makes on the web. Returns its id."""
    r = w.client.post("/trips", headers=w.heads[who], data={
        "name": name, "start": start, "end": end, **kw})
    assert r.headers.get("HX-Redirect"), r.text
    with SessionLocal() as s_:
        return (s_.query(m.Trip).filter_by(owner_id=w.ids[who], name=name)
                .order_by(m.Trip.created_at.desc()).first().id)


def _role(w, who, trip):  # noqa: F811
    with SessionLocal() as s_:
        return scope.trip_role(s_, s_.get(m.User, w.ids[who]), s_.get(m.Trip, trip))


def _rows(trip):
    """{user id: made for the household} of the trip's shares."""
    with SessionLocal() as s_:
        return {r.user_id: r.via_household
                for r in s_.query(m.TripMember).filter_by(trip_id=trip)}


def _family(w, *others, share=("ana",)):  # noqa: F811
    w.create()
    w.join(*(others or ("ben", "cam")))
    for who in share:
        _share(w, who)


def _token(w, who):  # noqa: F811
    with SessionLocal() as s_:
        return {"Authorization": "Bearer " + oauth.create_pat(
            s_, s_.get(m.User, w.ids[who]), "hs")[1]}


def _tool(w, who, tool, /, **arguments):  # noqa: F811
    r = w.client.post("/mcp", headers={
        **_token(w, who), "accept": "application/json, text/event-stream",
        "mcp-protocol-version": "2025-06-18"}, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": tool, "arguments": arguments}})
    return r.json()["result"]


@pytest.fixture
def live(w):  # noqa: F811
    """The world with the app's lifespan running, which MCP needs."""
    with w.client:
        yield w


# ------------------------------------------------------------------ what it shares
def test_off_until_the_person_turns_it_on_and_nothing_older(w):  # noqa: F811
    w.create()
    w.join("ben")
    before = _new(w, "ana", "Hs before")
    assert _rows(before) == {}
    _share(w, "ana")
    new, his = _new(w, "ana"), _new(w, "ben", "Hs his")
    assert _rows(before) == {} and _rows(his) == {}        # her choice, for hers alone
    assert _rows(new) == {w.ids["ben"]: True}
    assert _role(w, "ben", new) == "viewer"
    assert w.client.post(f"/trips/{new}", headers=w.heads["ben"],
                         data={"name": "Mine"}).status_code == 403
    _share(w, "ana", "0")
    assert _rows(_new(w, "ana", "Hs after")) == {} and _role(w, "ben", new) == "viewer"
    _share(w, "ana", "all-off")
    assert _rows(new) == {}


def test_a_trip_made_in_the_app_or_by_an_assistant_too(live):
    w = live  # noqa: F811
    _family(w, "ben")
    r = w.client.post("/api/v1/trips", headers=w.heads["ana"],
                      json={"name": "Hs app", "start_date": SOON})
    assert r.status_code == 201 and _rows(r.json()["id"]) == {w.ids["ben"]: True}
    made = _tool(w, "ana", "create_trip", name="Hs tool")["structuredContent"]
    assert _rows(made["id"]) == {w.ids["ben"]: True}


@pytest.mark.parametrize("case", ["booking", "from an archive", "off", "past"])
def test_a_trip_a_booking_makes(s, case):  # noqa: F811
    """Both legs log one after the other: the trip is shared once, when it is made."""
    ana, ben = Person(s, "ana"), Person(s, "ben")
    home_ = m.Household(name="Hs booking")
    s.add(home_)
    s.flush()
    long_ago = datetime.now(timezone.utc) - timedelta(days=60)
    for p in (ana, ben):
        s.add(m.HouseholdMember(user_id=p.user.id, household_id=home_.id, joined_at=long_ago,
                                shares_since=long_ago if p is ana and case != "off" else None))
    s.commit()
    try:
        legs = _round_trip("ANA", "LIS", ana.name)
        if case == "past":
            legs = (_flight("ANAA", "101", "YYZ", "LIS", "2021-03-01T21:00", "2021-03-02T09:30",
                            ana.name),
                    _flight("ANAB", "102", "LIS", "YYZ", "2021-03-10T12:00", "2021-03-10T15:00",
                            ana.name))
        real = ana.capture

        def capture(payload):
            item = real(payload)
            if case == "from an archive":
                item.source = {**item.source, "ref": "archive"}
                s.commit()
            return item
        ana.capture = capture
        items = ana.log(*legs)
        trip, = {i.trip_id for i in items}
        assert trip is not None
        assert _rows(trip) == ({ben.user.id: True} if case == "booking" else {})
        if case == "booking":                   # turned off for it, another leg brings nothing back
            household_sharing.off_for_trip(s, s.get(m.Trip, trip))
            ana.log(_flight("ANAC", "103", "LIS", "CDG", "2031-03-04T08:00", "2031-03-04T10:00",
                            ana.name))
            assert _rows(trip) == {}
    finally:
        s.query(m.HouseholdMember).filter_by(household_id=home_.id).delete()
        s.delete(home_)
        s.commit()


def test_not_an_import_a_copy_one_handed_over_nor_one_nobody_owns(w, tmp_path):  # noqa: F811
    _family(w, "ben", "cam", share=("ana", "ben", "cam"))
    with SessionLocal() as s_:
        ana = s_.get(m.User, w.ids["ana"])
        done = trip_file.import_trip(s_, ana, files._read(files._zip(), tmp_path))
        s_.commit()
        imported = getattr(done, "id", done)
        nobodys = m.Trip(name="Hs nobody's", source="manual", start_date=SOON)
        copy = m.Trip(name="Hs copy", source=scope.LINKED, owner_id=ana.id, start_date=SOON)
        s_.add_all([nobodys, copy])
        s_.commit()
        household_sharing.share_new(s_, nobodys)
        household_sharing.share_new(s_, copy)
        nobodys, copy = nobodys.id, copy.id
        assert s_.get(m.Trip, imported) is not None
    try:
        assert _rows(imported) == _rows(nobodys) == _rows(copy) == {}
        r = w.client.post(f"/trips/{nobodys}/owner", headers=w.heads["ada"],
                          data={"user_id": w.ids["ana"]})
        assert r.status_code == 303 and _rows(nobodys) == {}
    finally:
        with SessionLocal() as s_:
            s_.query(m.TripActivity).filter(m.TripActivity.trip_id == imported).delete()
            s_.query(m.Origin).filter(m.Origin.user_id == w.ids["ana"]).delete()
            s_.commit()


def test_one_already_over_when_it_is_made_is_not_shared(w):  # noqa: F811
    _family(w, "ben")
    assert _rows(_new(w, "ana", "Hs past", "2019-05-01", "2019-05-09")) == {}
    assert _rows(_new(w, "ana", "Hs undated", "")) == {w.ids["ben"]: True}


def test_someone_who_joins_later_sees_what_is_made_after(w):  # noqa: F811
    _family(w, "ben")
    first = _new(w, "ana", "Hs first")
    w.join("cam")
    second = _new(w, "ana", "Hs second")
    assert _role(w, "cam", first) is None and _role(w, "cam", second) == "viewer"


# ------------------------------------------------------------------ the end of it
def _by_hand(w, owner, trip, who):  # noqa: F811
    assert w.client.post(f"/trips/{trip}/share", headers=w.heads[owner],
                         data={"user_id": w.ids[who]}).status_code == 303


@pytest.mark.parametrize("how", ["leaves", "removed", "closed", "deactivated", "deleted"])
def test_ends_both_ways_and_nothing_else_does(w, how):  # noqa: F811
    _family(w, share=("ana", "ben"))
    hers, his = _new(w, "ana"), _new(w, "ben")
    kept, travels = _new(w, "ana", "Hs kept"), _new(w, "ana", "Hs travels")
    _by_hand(w, "ana", kept, "ben")
    with SessionLocal() as s_:
        roster.add_to_roster(s_, travels, s_.get(m.TravelerIdentity, w.travellers["ben"]))
        s_.commit()
    {"leaves": lambda: w.post("ben", "leave"),
     "removed": lambda: w.post("ana", f"members/{w.ids['ben']}/remove"),
     "closed": lambda: w.post("ana", "close"),
     "deactivated": lambda: w.client.post(f"/users/{w.ids['ben']}/active",
                                          headers=w.heads["ada"]),
     "deleted": lambda: _delete(w, "ben")}[how]()
    assert w.ids["ben"] not in _rows(hers) and _rows(his) == {}
    # Cam and Ana still share, unless the household is gone.
    assert (w.ids["cam"] in _rows(hers)) is (how != "closed")
    assert _rows(kept)[w.ids["ben"]] is False
    assert _role(w, "ben", travels) == "traveller"
    if how == "deactivated":
        w.client.post(f"/users/{w.ids['ben']}/active", headers=w.heads["ada"])
        assert w.ids["ben"] not in _rows(hers)
        assert w.member("ben").shares_since is None


def _delete(w, who, done=False):  # noqa: F811
    with SessionLocal() as s_:
        account_deletion.request(s_, s_.get(m.User, w.ids[who]),
                                 actor=s_.get(m.User, w.ids["ada"]))
        if done:
            account_purge.purge(s_, w.ids[who])
            s_.commit()


def test_a_household_never_inherits_a_trip(w):  # noqa: F811
    """A trip only its household saw is deleted with its owner's account, and one handed
    over to a friend is no longer the household's to see."""
    _family(w, "ben")
    alone, handed = _new(w, "ana", "Hs alone"), _new(w, "ana", "Hs handed")
    with SessionLocal() as s_:
        s_.add(m.TripMember(trip_id=handed, user_id=w.ids["cam"]))
        s_.commit()
        assert [u.id for u in account_purge.accounts_on(
            s_, s_.get(m.Trip, alone), leaver_id=w.ids["ana"])] == []
    _delete(w, "ana", done=True)
    with SessionLocal() as s_:
        assert s_.get(m.Trip, alone) is None
        assert s_.get(m.Trip, handed).owner_id == w.ids["cam"]
    assert _rows(handed) == {} and _role(w, "ben", handed) is None


def test_joining_and_leaving_twice_and_another_household_is_another_choice(w):  # noqa: F811
    _family(w, "ben", share=("ana", "ben"))
    for _ in range(2):
        hers = _new(w, "ana")
        assert _role(w, "ben", hers) == "viewer"
        w.post("ben", "leave")
        assert _rows(hers) == {}
        w.join("ben")
        assert _role(w, "ben", hers) is None                    # nothing older comes back
        assert w.member("ben").shares_since is None
        assert _rows(_new(w, "ben")) == {}
    w.post("ben", "leave")
    assert w.post("ben", "sharing", on="1").status_code == 404   # nobody to share with


# ------------------------------------------------------------------ the trip's own page
def test_the_owner_turns_it_off_for_one_trip_and_it_stays_off(w):  # noqa: F811
    _family(w)
    trip, other = _new(w, "ana"), _new(w, "ana", "Hs other")
    _by_hand(w, "ana", trip, "cam")
    page = w.client.get(f"/trips/{trip}", headers=w.heads["ana"]).text
    assert f"{w.name('ben')} · can view, through the household" in page
    assert f"{w.name('cam')} · can view</span>" in page
    off = f"/trips/{trip}/unshare-household"
    assert off in page and off not in w.client.get(f"/trips/{trip}", headers=w.heads["ben"]).text
    assert w.client.post(off, headers=w.heads["ben"]).status_code == 403
    assert w.client.post(off, headers=w.heads["sam"]).status_code == 404
    assert w.client.post(off, headers=w.heads["ana"]).status_code == 303
    assert _rows(trip) == {w.ids["cam"]: False}
    assert set(_rows(other).values()) == {True} and len(_rows(other)) == 2
    w.join("sam")
    _share(w, "ana")
    assert _rows(trip) == {w.ids["cam"]: False}


def test_the_mark_is_for_the_owner_and_the_household_only(w):  # noqa: F811
    """To a friend on the trip it would say who lives with whom (§5)."""
    _family(w, "ben")
    trip = _new(w, "ana")
    with SessionLocal() as s_:
        roster.add_to_roster(s_, trip, s_.get(m.TravelerIdentity, w.travellers["cam"]))
        s_.commit()

    def shares(who):
        return w.client.get(f"/api/v1/trips/{trip}/shares", headers=w.heads[who]).json()["shares"]
    assert [x["via_household"] for x in shares("ana") + shares("ben")] == [True, True]
    assert [(x["username"], x["via_household"]) for x in shares("cam")] == [(w.name("ben"), False)]
    assert "household" not in _sharing_tab(w, "cam", trip)
    assert "through the household" in _sharing_tab(w, "ben", trip)


def _sharing_tab(w, who, trip):  # noqa: F811
    page = w.client.get(f"/trips/{trip}", headers=w.heads[who]).text
    return re.search(r'id="sec-sharing".*?</section>', page, re.S).group(0)


def test_it_introduces_nobody(w):  # noqa: F811
    """Ben sees Ana's trip with Cam on it. Neither picked the other: they aren't offered
    to each other, and a name on Ben's booking puts neither Ana nor Cam on a trip (D-288)."""
    _family(w, "ben")
    trip = _new(w, "ana")
    with SessionLocal() as s_:
        roster.add_to_roster(s_, trip, s_.get(m.TravelerIdentity, w.travellers["cam"]))
        s_.commit()
        ben, cam = (s_.get(m.User, w.ids[n]) for n in ("ben", "cam"))
        assert w.travellers["cam"] not in scope.visible_traveler_ids(s_, ben)
        assert w.travellers["ana"] not in scope.visible_traveler_ids(s_, ben, household=False)
        assert w.travellers["ben"] not in scope.visible_traveler_ids(s_, cam)
        for a, b in ((ben, cam), (cam, ben)):
            assert s_.query(m.User).filter(m.User.id == b.id,
                                           scope.known_account_filter(s_, a)).count() == 0


def test_the_household_comes_first_where_people_are_picked(w):  # noqa: F811
    _family(w, "cam", share=())
    trip = _new(w, "ana")
    with SessionLocal() as s_:                      # someone else she knows, earlier by name
        s_.add(m.TripMember(trip_id=trip, user_id=w.ids["ben"]))
        s_.add(m.TravelerIdentity(display_name=f"Aa {w.tag}", owner_id=w.ids["ana"], kind="guest"))
        s_.commit()
    other = _new(w, "ana", "Hs other")
    api = w.client.get(f"/api/v1/trips/{other}/shares", headers=w.heads["ana"]).json()["choices"]
    assert [(c["username"], c["household"]) for c in api] == [(w.name("cam"), True),
                                                             (w.name("ben"), False)]
    available = w.client.get(f"/api/v1/trips/{other}/travelers",
                             headers=w.heads["ana"]).json()["available"]
    assert [a["household"] for a in available] == [True, False, False]
    page = w.client.get(f"/trips/{other}", headers=w.heads["ana"]).text
    assert page.count('<optgroup label="Your household">') == 2
    assert page.index(f"Hh Cam {w.tag}</option>") < page.index(f"Aa {w.tag}</option>")


def test_every_way_to_see_a_trip_gives_one_role_everywhere(live):
    """§4.2, row by row: scope, the web, the API and MCP say the same. (A managed
    account's row belongs to §4.1.)"""
    w = live  # noqa: F811
    _family(w, "ben")
    auto = _new(w, "ana")
    with SessionLocal() as s_:
        def trip(owner, **kw):
            t = m.Trip(name="Hs role", owner_id=owner and w.ids[owner], start_date=SOON, **kw)
            s_.add(t)
            s_.flush()
            return t.id
        travels, by_hand, nobodys, support = (trip("ana"), trip("ana"), trip(None), trip("cam"))
        joined = trip("sam", source=scope.LINKED)
        s_.add_all([m.TripTraveler(trip_id=travels, traveler_id=w.travellers["ben"]),
                    m.TripMember(trip_id=by_hand, user_id=w.ids["cam"])])
        s_.get(m.User, w.ids["cam"]).share_with_admins = True
        s_.commit()
    expected = [("ana", auto, "owner"), ("ben", auto, "viewer"), ("cam", auto, None),
                ("sam", auto, None), ("ada", auto, None), ("ben", travels, "traveller"),
                ("cam", by_hand, "viewer"), ("ben", by_hand, None), ("ada", nobodys, "admin"),
                ("ana", nobodys, None), ("ada", support, "viewer"), ("ana", support, None),
                ("sam", joined, "viewer"), ("ada", joined, None)]
    try:
        for who, tid, role in expected:
            row = (who, role)
            assert _role(w, who, tid) == role, row
            page = w.client.get(f"/trips/{tid}", headers=w.heads[who])
            assert page.status_code == (200 if role else 404), row
            edit = w.client.post(f"/trips/{tid}", headers=w.heads[who], data={"name": "Hs role"})
            may = role in ("owner", "traveller", "admin")
            assert edit.status_code == (200 if may else 403 if role else 404), row
            api = w.client.get(f"/api/v1/trips/{tid}", headers=w.heads[who])
            assert api.status_code == (200 if role else 404), row
            told = _tool(w, who, "get_trip", trip_id=tid)
            if role:
                assert api.json()["trip"]["my_role"] == role, row
                assert told["structuredContent"]["trip"]["my_role"] == role, row
            else:
                assert "not found" in str(told), row
    finally:
        with SessionLocal() as s_:
            s_.query(m.Trip).filter(m.Trip.name == "Hs role").delete()
            s_.commit()


# ------------------------------------------------------------------ the choice is theirs
def test_only_their_own_app_or_browser_chooses_and_nobody_is_told(w):  # noqa: F811
    _family(w, "ben", share=())
    url = "/api/v1/me/household/sharing"
    for path, body in ((url, {"share_new_trips": True}), ("/api/v1/me/household/leave", {})):
        send = w.client.put if path == url else w.client.post
        assert send(path, headers=_token(w, "ben"), json=body).status_code == 403
    assert w.client.put(url, headers=w.heads["sam"],
                        json={"share_new_trips": True}).status_code == 404
    assert w.client.put(url, headers=w.heads["ben"],
                        json={"share_new_trips": True}).json()["share_new_trips"] is True
    r = w.client.get("/api/v1/me/household", headers=w.heads["ana"])
    assert r.json()["share_new_trips"] is False and "shares" not in r.text     # Ana manages it
    assert "On since" in w.page("ben") and "On since" not in w.page("ana")
    out = w.client.put(url, headers=w.heads["ben"],
                       json={"share_new_trips": False, "end_shared": True}).json()
    assert (out["share_new_trips"], out["shared_trips"]) == (False, 0)
    with SessionLocal() as s_:
        assert not {"household_sharing_on", "household_sharing_off"} & {
            a for a, in s_.query(m.AccountEvent.action).filter_by(user_id=w.ids["ana"])}


def test_the_page_before_a_yes_says_what_sharing_would_mean(w):  # noqa: F811
    w.create()
    w.post("ana", "invite", who=w.name("ben"))
    page = " ".join(w.page("ben").split())
    assert "Joining shares none of your trips" in page
    assert "whoever joins later, could then view them" in page


def test_a_household_through_the_api(w):  # noqa: F811
    """The rest of §9: the same rules as the web's page."""
    api = "/api/v1/me/household"

    def ask(who, method, path="", /, **body):
        return w.client.request(method, api + path, headers=w.heads[who], json=body or None)
    assert ask("ana", "GET").status_code == 404
    assert ask("ana", "POST", name="Hs api").status_code == 201
    assert ask("ana", "POST", name="Again").status_code == 409
    assert ask("ana", "PATCH", name="Hs family").json()["name"] == "Hs family"
    # The same answer for a real account and a made-up one.
    real, fake = (ask("ana", "POST", "/invites", who=x).json()
                  for x in (w.name("ben"), "made-up"))
    assert [set(r) for r in real + fake] == [{"id", "who", "created_at", "expires_at"}] * 3
    ask("ana", "DELETE", f"/invites/{fake[-1]['id']}")
    assert [i["who"] for i in ask("ana", "GET", "/invites").json()] == [w.name("ben")]
    row, = ask("ben", "GET", "/incoming").json()
    assert (row["household"], row["from_username"]) == ("Hs family", w.name("ana"))
    assert ask("cam", "POST", f"/incoming/{row['id']}/accept").status_code == 404
    joined = ask("ben", "POST", f"/incoming/{row['id']}/accept").json()
    assert [(p["username"], p["manager"], p["you"]) for p in joined["members"]] == [
        (w.name("ana"), True, False), (w.name("ben"), False, True)]
    for method, path, body in (("GET", "/invites", {}), ("POST", "/invites", {"who": "x"}),
                               ("POST", "/links", {}), ("PATCH", "", {"name": "x"}),
                               ("POST", "/close", {"copies": []}),
                               ("DELETE", f"/members/{w.ids['ana']}", {})):
        assert ask("ben", method, path, **body).status_code == 403, path
    code = ask("ana", "POST", "/links").json()["url"].partition("#")[2]
    row, = ask("cam", "POST", "/incoming/claim", code=code).json()
    assert ask("cam", "POST", f"/incoming/{row['id']}/decline").status_code == 204
    assert ask("ana", "POST", "/leave", copies=[]).status_code == 409      # the only manager
    assert ask("ana", "POST", f"/members/{w.ids['ben']}/manager").status_code == 200
    assert ask("ana", "DELETE", f"/members/{w.ids['ben']}").status_code == 409
    assert ask("ana", "POST", "/step-down").json()["can_manage"] is False
    assert ask("ana", "POST", "/leave", copies=[]).status_code == 204
    assert ask("ben", "POST", "/close", copies=[]).status_code == 204
    assert w.role("ben") is None and ask("ben", "GET").status_code == 404


# ------------------------------------------------------------------ who else is on it
def test_someone_on_the_trip_or_shared_by_hand_is_left_alone(w):  # noqa: F811
    _family(w)
    with SessionLocal() as s_:
        ana = s_.get(m.User, w.ids["ana"])
        t = m.Trip(name="Hs both", owner_id=ana.id, start_date=SOON)
        s_.add(t)
        s_.flush()
        s_.add_all([m.TripTraveler(trip_id=t.id, traveler_id=w.travellers["ben"]),
                    m.TripMember(trip_id=t.id, user_id=w.ids["cam"])])
        s_.commit()
        household_sharing.share_new(s_, t)
        tid = t.id
    assert _rows(tid) == {w.ids["cam"]: False}
    w.post("cam", "leave")
    assert _role(w, "cam", tid) == "viewer" and _role(w, "ben", tid) == "traveller"


def test_a_request_accepted_makes_it_the_owners_own(w):  # noqa: F811
    _family(w, "ben")
    trip = _new(w, "ana")
    with SessionLocal() as s_:
        row = m.TripShareRequest(trip_id=trip, requested_by=w.ids["ana"], user_id=w.ids["ben"],
                                 typed="x", expires_at=datetime.now(timezone.utc)
                                 + timedelta(days=1))
        s_.add(row)
        s_.commit()
        assert trip_sharing.accept(s_, s_.get(m.User, w.ids["ben"]), row.id) == trip
        s_.query(m.TripShareRequest).filter_by(trip_id=trip).delete()
        s_.commit()
    assert _rows(trip) == {w.ids["ben"]: False}


def test_a_login_the_owner_has_not_agreed_to_gets_in_no_other_way(w):  # noqa: F811
    _family(w, "ben")
    with SessionLocal() as s_:
        s_.add(m.RosterWait(owner_id=w.ids["ana"], traveler_id=w.travellers["ben"]))
        s_.commit()
    try:
        assert _rows(_new(w, "ana")) == {}
    finally:
        with SessionLocal() as s_:
            s_.query(m.RosterWait).filter_by(owner_id=w.ids["ana"]).delete()
            s_.commit()


# ------------------------------------------------------------------ at the same moment
def _together(*jobs):
    start, wrong = threading.Barrier(len(jobs)), []

    def run(job):
        try:
            start.wait()
            job()
        except Exception as why:              # noqa: BLE001
            wrong.append(why)
    threads = [threading.Thread(target=run, args=(j,)) for j in jobs]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    assert not wrong, wrong


@pytest.mark.parametrize("what", ["leave", "close", "join", "off"])
def test_at_the_same_moment_as_a_trip_is_made(w, what):  # noqa: F811
    """Whichever comes first, no share is left with somebody outside."""
    _family(w, "ben")
    for n in range(4):
        if what == "join":
            w.post("ana", "invite", who=w.name("cam"))
            act = lambda i=w.invitation("cam")[-1]: w.post("cam", f"invitations/{i}/accept")  # noqa: E731
        else:
            act = {"leave": lambda: w.post("ben", "leave"), "close": lambda: w.post("ana", "close"),
                   "off": lambda: w.post("ana", "sharing", on="all-off")}[what]
        _together(act, *(lambda i=i: _new(w, "ana", f"Hs race {n} {i}") for i in range(2)))
        with SessionLocal() as s_:
            here = {u for (u,) in s_.query(m.HouseholdMember.user_id)}
            for row, owner in s_.query(m.TripMember, m.Trip.owner_id).join(
                    m.Trip, m.Trip.id == m.TripMember.trip_id).filter(
                    m.TripMember.via_household.is_(True)):
                assert {row.user_id, owner} <= here
        if what == "leave":
            w.join("ben")
        elif what == "close":
            _family(w, "ben")
        elif what == "join":
            w.post("cam", "leave")
        else:
            _share(w, "ana")


# ------------------------------------------------------------------ let in with a password only
def _trip_of(uid, name="St ownerless hs"):
    """A trip somebody makes now, shared if they chose to. The name is one `home` cleans."""
    with SessionLocal() as s_:
        t = m.Trip(name=name, owner_id=uid, start_date=SOON)
        s_.add(t)
        s_.commit()
        household_sharing.share_new(s_, t)
        return t.id


def _sees(uid, trip):
    with SessionLocal() as s_:
        return scope.can_view_trip(s_, s_.get(m.User, uid), s_.get(m.Trip, trip))


def _let_in(ids, by, *, mfa=False, name="st-xan"):
    """`by`'s browser invites a new account, which joins."""
    xan = _user(name)
    _signed_in(ids[by], mfa=mfa).post(f"{PAGE}/invite", data={"who": name})
    with SessionLocal() as s_:
        user = s_.get(m.User, xan)
        joined = households.accept(s_, user, households.incoming(s_, user)[0]["id"])
    households.tell_joined(xan, joined)
    return xan


def _chooses(uid, mfa=False):
    assert "msg=" in _signed_in(uid, mfa=mfa).post(
        f"{PAGE}/sharing", data={"on": "1"}).headers["location"]


@pytest.mark.parametrize("by", ["ana", "a manager her password made"])
def test_someone_a_password_let_in_sees_nothing_until_it_is_said(home, by):  # noqa: F811
    """Whoever has Ana's password brings Xan in, themself or through Eve. Once Ana has a
    second step, Ben's and her own new trips don't reach Xan, and the earlier ones wait."""
    _chooses(home["ben"])
    if by != "ana":
        _signed_in(home["ana"], mfa=False).post(f"{PAGE}/members/{home['eve']}/manager")
    xan = _let_in(home, "ana" if by == "ana" else "eve")
    before = _trip_of(home["ben"])
    assert _sees(xan, before)                                # nothing stands in between yet
    _enrol(home["ana"])
    after = _trip_of(home["ben"])
    assert not _sees(xan, before) and not _sees(xan, after)
    assert _sees(home["ana"], after)
    ana = _signed_in(home["ana"], mfa=True)
    assert "joined your household: sees no trips" in _access(ana)[0]
    # Neither a password alone, nor Xan, nor somebody who manages nothing says who it is.
    for c in (_signed_in(home["ana"], mfa=False), _signed_in(xan, mfa=False),
              _signed_in(home["ben"], mfa=False)):
        c.post(f"{PAGE}/members/{xan}/belongs")
        assert not _sees(xan, before)
    assert "msg=" in ana.post(f"{PAGE}/members/{xan}/belongs").headers["location"]
    assert _sees(xan, before) and not _sees(xan, after)      # none of what was made meanwhile
    assert _sees(xan, _trip_of(home["ben"]))


def test_all_right_or_not_me_answers_too(home):  # noqa: F811
    _chooses(home["ben"])
    xan, yan = _let_in(home, "ana"), _let_in(home, "ana", name="st-yan")
    before = _trip_of(home["ben"])
    _enrol(home["ana"])
    ana = _signed_in(home["ana"], mfa=True)
    ana.post("/account/access", data={"remove": f"member:{yan}", "seen": _access(ana)[1]})
    with SessionLocal() as s_:
        assert s_.get(m.HouseholdMember, yan) is None
    assert yan not in _rows(before)
    _all_right(ana)
    assert _sees(xan, before)


def test_required_by_the_server_they_wait_and_lifting_it_ends_that(home):  # noqa: F811
    from app import second_step
    _chooses(home["ben"])
    xan = _let_in(home, "ana")
    trip = _trip_of(home["ben"])
    _require()
    assert not _sees(xan, trip)
    with SessionLocal() as s_:
        second_step._put(s_, second_step._REQUIRED, "")
        s_.commit()
    assert _sees(xan, trip)


def test_let_in_with_a_proven_step_is_no_question(home):  # noqa: F811
    _enrol(home["ana"])
    _chooses(home["ben"])
    xan = _let_in(home, "ana", mfa=True)
    with SessionLocal() as s_:                    # the fixture doesn't say who let Ben in
        s_.get(m.HouseholdMember, home["ben"]).joined_with = "step"
        s_.commit()
    _require()
    assert _sees(xan, _trip_of(home["ben"]))


def test_a_choice_only_a_password_made_ends_with_the_second_step(home):  # noqa: F811
    """Ana hadn't chosen it. She is told, and can turn it on again."""
    _chooses(home["ana"])
    first = _trip_of(home["ana"])
    _enrol(home["ana"])
    ana = _signed_in(home["ana"], mfa=True)
    assert "was turned off, because only your password" in _access(ana)[0]
    assert _rows(_trip_of(home["ana"])) == {} and _rows(first)       # listed there, with Remove
    _signed_in(home["ana"], mfa=False).post(f"{PAGE}/sharing", data={"on": "1"})
    assert _rows(_trip_of(home["ana"])) == {}
    _chooses(home["ana"], mfa=True)
    assert _rows(_trip_of(home["ana"]))
    assert "can view the new trips you make" in _access(ana)[0]


def test_those_who_share_are_mailed_when_somebody_joins(home, mail):  # noqa: F811
    _chooses(home["ben"])
    assert [to for to, _, body in mail if "now shared with everyone" in body] == [
        "st-ben@example.test"]
    mail.clear()
    _let_in(home, "ana")
    assert [to for to, _, body in mail if "You share new trips" in body] == ["st-ben@example.test"]


@pytest.mark.parametrize("how", ["web", "api"])
def test_the_answer_goes_out_before_any_of_those_mails(home, how, monkeypatch):  # noqa: F811
    """Else the time it takes tells whoever joins how many there share."""
    import asyncio
    from app import email as email_mod
    from app.main import app
    for who in ("ana", "ben", "eve"):
        _chooses(home[who])
    xan = _user("st-xan")
    _signed_in(home["ana"], mfa=False).post(f"{PAGE}/invite", data={"who": "st-xan"})
    with SessionLocal() as s_:
        invite = households.incoming(s_, s_.get(m.User, xan))[0]["id"]
    mailed, answered = [], threading.Event()
    # As slow as can be: a mail goes only once the answer is out, or shows that it didn't wait.
    monkeypatch.setattr(email_mod, "send_email", lambda to, *a: mailed.append(
        (to, answered.wait(5))) or True)
    path = (f"{PAGE}/invitations/{invite}/accept" if how == "web"
            else f"/api/v1/me/household/incoming/{invite}/accept")
    cookie = "; ".join(f"{c.name}={c.value}" for c in _signed_in(xan, mfa=False).cookies.jar)
    asked = []

    async def receive():
        if asked:
            await asyncio.sleep(30)
        asked.append(1)
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            assert message["status"] in (200, 303)
        else:                            # all of it; a middleware may send an empty end later
            answered.set()
    asyncio.run(app({"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                     "method": "POST", "path": path, "raw_path": path.encode(), "root_path": "",
                     "scheme": "http", "query_string": b"", "client": ("127.0.0.1", 5000),
                     "server": ("testserver", 80),
                     "headers": [(b"host", b"testserver"), (b"origin", b"http://testserver"),
                                 (b"content-length", b"0"), (b"cookie", cookie.encode())]},
                    receive, send))
    assert sorted(mailed) == [(f"st-{n}@example.test", True) for n in ("ana", "ben", "eve", "xan")]


def test_a_founder_who_steps_down_still_belongs(home):  # noqa: F811
    _chooses(home["ben"])
    ana = _signed_in(home["ana"], mfa=False)
    ana.post(f"{PAGE}/members/{home['ben']}/manager")
    ana.post(f"{PAGE}/step-down")
    with SessionLocal() as s_:              # known for longer, so that only Ana is in question
        s_.get(m.HouseholdMember, home["ben"]).joined_with = "step"
        s_.commit()
    _require()
    assert _sees(home["ana"], _trip_of(home["ben"]))


def test_what_somebody_unsure_shares_opens_for_nobody_until_they_are_confirmed(home):  # noqa: F811
    xan = _let_in(home, "ana")
    _chooses(xan)
    before = _trip_of(xan)
    assert _sees(home["ben"], before)
    _enrol(home["ana"])
    after = _trip_of(xan)
    for trip in (before, after):
        assert not _sees(home["ben"], trip)
        with SessionLocal() as s_:
            ben = s_.get(m.User, home["ben"])
            assert trip not in scope.visible_trip_ids(s_, ben)
            assert scope.household_trip_ids(s_, ben) == set()
    page = _signed_in(xan, mfa=False).get(f"/trips/{after}").text
    assert "waits for a manager of the household" in page and "can view, through" not in page
    _signed_in(home["ana"], mfa=True).post(f"{PAGE}/members/{xan}/belongs")
    assert _sees(home["ben"], before) and _sees(home["ben"], after)


def test_the_sharing_tab_says_who_waits_and_only_to_the_household(home):  # noqa: F811
    _chooses(home["ben"])
    xan, friend = _let_in(home, "ana"), _user("st-fay")
    trip = _trip_of(home["ben"])
    with SessionLocal() as s_:
        s_.add(m.TripMember(trip_id=trip, user_id=friend))
        s_.commit()
    _enrol(home["ana"])

    def told(uid):
        c = _signed_in(uid, mfa=False)
        tab = re.search(r'id="sec-sharing".*?</section>', c.get(f"/trips/{trip}").text, re.S)
        api = {x["user_id"]: x["waiting"]
               for x in c.get(f"/api/v1/trips/{trip}/shares").json()["shares"]}
        return tab.group(0), api
    tab, api = told(home["ben"])
    assert "st-xan · waits for a manager" in tab and api[xan] is True and api[friend] is False
    tab, api = told(friend)
    assert "st-xan" not in tab and "waits" not in tab and xan not in api


# ------------------------------------------------------------------ a relative's trip isn't yours
def test_a_relatives_trip_is_never_your_next_one(w):  # noqa: F811
    """It is sooner than Ben's own, and stays in his Trips list, last and marked."""
    from app import trip_themes
    from app.trips import nextup
    _family(w, "ben")
    hers = _new(w, "ana", "Hs hers")
    late = (datetime.now(timezone.utc) + timedelta(days=60)).date().isoformat()
    with SessionLocal() as s_:
        s_.add(m.TripActivity(trip_id=hers, type="note", starts_at=f"{SOON}T09:00",
                              values={"title": "Hs her walk", "when": f"{SOON}T09:00"}))
        s_.commit()

    def dash():
        return w.client.get("/api/v1/dashboard?window_h=168", headers=w.heads["ben"]).json()
    try:
        assert dash()["next_trip"] is None and dash()["next_activity"] is None
        his = _new(w, "ben", "Hs his", late)
        out = dash()
        assert out["next_trip"]["id"] == his and out["next_activity"] is None
        assert (out["upcoming_count"], out["trip_count"]) == (1, 2)
        front = w.client.get("/", headers=w.heads["ben"]).text
        assert "Hs his" in front and "Hs hers" not in front and "Hs her walk" not in front
        with SessionLocal() as s_:
            ben = s_.get(m.User, w.ids["ben"])
            assert trip_themes.next_trip(s_, ben, nextup.now_key()).id == his
        page = w.client.get("/trips", headers=w.heads["ben"]).text
        assert page.index("Hs his") < page.index("Shared by your household") < page.index("Hs hers")
        api = {t["id"]: t["via_household"] for t in
               w.client.get("/api/v1/trips", headers=w.heads["ben"]).json()}
        assert api == {hers: True, his: False}
        _by_hand(w, "ana", hers, "ben")                     # one shared by hand is as before
        assert dash()["next_trip"]["id"] == hers
        assert "Shared by your household" not in w.client.get(
            "/trips", headers=w.heads["ben"]).text
    finally:
        with SessionLocal() as s_:
            s_.query(m.TripActivity).filter_by(trip_id=hers).delete()
            s_.commit()


def test_seeing_someone_on_a_relatives_trip_is_not_agreeing_to_them(w):  # noqa: F811
    """Sam's trip has Cam waiting, and Ben is on it. Ana's, shared by her, has Cam let in."""
    _family(w, "ben")
    hers = _new(w, "ana")
    with SessionLocal() as s_:
        his = m.Trip(name="Hs sams", owner_id=w.ids["sam"], start_date=SOON)
        s_.add(his)
        s_.flush()
        s_.add_all([m.TripTraveler(trip_id=his.id, traveler_id=w.travellers["ben"]),
                    m.TripTraveler(trip_id=his.id, traveler_id=w.travellers["cam"],
                                   awaiting_owner=True),
                    m.TripTraveler(trip_id=hers, traveler_id=w.travellers["cam"])])
        s_.commit()
        assert roster.waits_for(s_, w.ids["ben"], [w.travellers["cam"]]) == {w.travellers["cam"]}


def test_what_viewers_see_is_said_before_the_choice(w):  # noqa: F811
    w.create()
    w.post("ana", "invite", who=w.name("ben"))
    own, asked = (" ".join(w.page(x).split()) for x in ("ana", "ben"))
    assert "with its notes and booking references" in own and "can tell" in own
    assert "with their notes and booking references" in asked


# ------------------------------------------------------------------ the migration's way back
def test_going_back_leaves_no_share_behind():
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "m0080", Path(__file__).parent.parent / "alembic/versions/0080_household_sharing.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert engine is not None
    import sqlalchemy as sa
    other = sa.create_engine("sqlite://")
    m.Base.metadata.create_all(other)
    with other.begin() as c:
        for i, via in (("a", True), ("b", False)):
            c.execute(m.TripMember.__table__.insert().values(id=i, trip_id="t", user_id=i,
                                                             via_household=via))
        for i, by in (("a", "a"), ("b", "a")):                    # who started it, and one named
            c.execute(m.HouseholdMember.__table__.insert().values(
                user_id=i, household_id="h", role="manager", manager_by=by))
        with Operations.context(MigrationContext.configure(c)):
            mod.downgrade()
            mod.upgrade()
            mod.upgrade()
        assert c.execute(sa.text("SELECT id, via_household FROM trip_members")).all() == [("b", 0)]
        assert c.execute(sa.text("SELECT shares_since FROM household_members")
                         ).all() == [(None,)] * 2
        assert c.execute(sa.text("SELECT user_id, joined_with FROM household_members "
                                 "ORDER BY user_id")).all() == [("a", "step"), ("b", None)]
