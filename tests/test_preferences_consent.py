"""D-289: on a trip, a person's preferences count for the others only after they
say yes. Who is asked for each way onto a trip, that nobody else can answer, and
that a "no", no answer and an empty profile read the same to everyone else. All
data is invented."""
import json
import os
import re
import subprocess
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import sqlalchemy as sa  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import account_purge, archive, authn, committing, mcp_server  # noqa: E402
from app import models as m  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.trips import who  # noqa: E402

m.Base.metadata.create_all(engine)
SECRET = "zz-invented-nut"
YES, NO, UNASKED = "yes", "no", None


class World:
    """Ana owns the trip. Ben and Cam have logins and Ada is an admin; Gran has a
    profile and no login. Only Ben's profile holds SECRET."""

    def __init__(self):
        self.tag = uuid.uuid4().hex[:6]
        self.uid, self.tid, self.web, self.api = {}, {}, {}, {}
        with SessionLocal() as s:
            for n in ("ana", "ben", "cam", "ada", "gran"):
                t = m.TravelerIdentity(display_name=f"Pc {n.title()} {self.tag}", kind="guest")
                s.add(t)
                s.flush()
                self.tid[n] = t.id
                if n == "gran":
                    t.owner_id = self.uid["ana"]
                    continue
                u = m.User(username=f"pc-{n}-{self.tag}", auth_source="local",
                           email=f"pc-{n}-{self.tag}@example.test", is_admin=n == "ada",
                           traveler_id=t.id)
                s.add(u)
                s.flush()
                self.uid[n] = u.id
                self.web[n] = {"Cookie": f"{settings.auth_cookie_name}="
                                         f"{authn.issue_web_token(u)}"}
                self.api[n] = {"Authorization": f"Bearer {authn.issue_access_token(u)}"}
            for n, food in (("ana", {"allergies": "zz-ana"}), ("ben", {"allergies": SECRET}),
                            ("gran", {"allergies": "zz-gran"})):
                s.add(m.DiscoveryProfile(traveler_id=self.tid[n], values={
                    "food": food, "practical": {"mobility": "limited" if n == "ben"
                                                else "no_limits"}}))
            s.commit()
        self.client = TestClient(app, follow_redirects=False)
        self.trip = self.new_trip()

    def name(self, n):
        return f"Pc {n.title()} {self.tag}"

    def new_trip(self, *on, owner="ana", days=30, **kw):
        """A trip, and rows for `on` as a path that doesn't know who acts leaves them."""
        start = datetime.now(timezone.utc).date() + timedelta(days=days)
        with SessionLocal() as s:
            t = m.Trip(name=f"Pc trip {uuid.uuid4().hex[:6]}", owner_id=self.uid[owner],
                       start_date=start.isoformat(),
                       end_date=(start + timedelta(days=3)).isoformat(), **kw)
            s.add(t)
            s.flush()
            for n in on:
                who.add_to_roster(s, t.id, s.get(m.TravelerIdentity, self.tid[n]))
            s.commit()
            return t.id

    def answer(self, n, trip=None):
        """What is stored for someone, without the app's own reader."""
        with SessionLocal() as s:
            row = s.get(m.TripTraveler, {"trip_id": trip or self.trip,
                                         "traveler_id": self.tid[n]})
            assert not (row.prefs_yes_at and row.prefs_no_at)
            return YES if row.prefs_yes_at else NO if row.prefs_no_at else UNASKED

    def say(self, n, include, trip=None, **kw):
        return self.client.post(f"/trips/{trip or self.trip}/my-preferences",
                                headers=self.web[n], data={"include": include, **kw})

    def snapshot(self, n="ana", trip=None):
        r = self.client.get(f"/api/v1/trips/{trip or self.trip}", headers=self.api[n])
        assert r.status_code == 200, r.text
        return r.json()

    def as_user(self, n, fn):
        with SessionLocal() as s:
            return fn(s, s.get(m.User, self.uid[n]))


@pytest.fixture
def w(monkeypatch):
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "auth_cookie_secure", False)
    world = World()
    yield world
    with SessionLocal() as s:
        uids, tids = list(world.uid.values()), list(world.tid.values())
        trips = [t for (t,) in s.query(m.Trip.id).filter(m.Trip.owner_id.in_(uids))]
        for M, col, ids in ((m.TripTraveler, "trip_id", trips), (m.TripMember, "trip_id", trips),
                            (m.Trip, "id", trips), (m.DiscoveryProfile, "traveler_id", tids),
                            (m.AccountEvent, "user_id", uids), (m.OAuthGrant, "user_id", uids),
                            (m.PersonalApiToken, "user_id", uids),
                            (m.OAuthClient, "id", [f"pc-client-{world.tag}"]),
                            (m.User, "id", uids),
                            (m.User, "traveler_id", tids), (m.TravelerIdentity, "id", tids)):
            s.query(M).filter(getattr(M, col).in_(ids)).delete(synchronize_session=False)
        s.commit()


@pytest.fixture
def tool(w):
    """Call an MCP tool as someone."""
    def call(n, fn, **kw):
        token = mcp_server._caller_id.set(w.uid[n])
        try:
            return fn(**kw)
        finally:
            mcp_server._caller_id.reset(token)
    return call


# ------------------------------------------------------------------ ways onto a trip
def test_creating_a_trip_is_a_yes(w, tool):
    r = w.client.post("/trips", headers=w.web["ana"], data={"name": "Pc web"})
    assert r.status_code < 400
    api = w.client.post("/api/v1/trips", headers=w.api["ana"], json={"name": "Pc api"}).json()
    agent = tool("ana", mcp_server.create_trip, name="Pc mcp")
    with SessionLocal() as s:
        web = s.query(m.Trip).filter_by(name="Pc web", owner_id=w.uid["ana"]).one().id
    for trip in (web, api["id"], agent["id"]):
        assert w.answer("ana", trip) == YES


def _web(w, tool, by, body):
    path = "travelers/new" if "name" in body else "travelers"
    assert w.client.post(f"/trips/{w.trip}/{path}", headers=w.web[by],
                         data=body).status_code == 200


def _api(w, tool, by, body):
    assert w.client.post(f"/api/v1/trips/{w.trip}/travelers", headers=w.api[by],
                         json=body).status_code == 200


def _mcp(w, tool, by, body):
    tool(by, mcp_server.add_trip_traveler, trip_id=w.trip, **body)


@pytest.mark.parametrize("path, own", [(_web, YES), (_api, YES), (_mcp, UNASKED)])
def test_adding_yourself_is_a_yes_by_your_own_hand_only(w, tool, path, own):
    path(w, tool, "ana", {"traveler_id": w.tid["ana"]})
    assert w.answer("ana") == own
    # Ben travels with her from here on, so she may add him; he hasn't agreed.
    w.new_trip("ana", "ben")
    path(w, tool, "ana", {"traveler_id": w.tid["ben"]})
    assert w.answer("ben") == UNASKED
    # Being on it already is not an answer, and neither is adding yourself again.
    path(w, tool, "ben", {"traveler_id": w.tid["ben"]})
    assert w.answer("ben") == UNASKED


@pytest.mark.parametrize("path, own", [(_web, YES), (_api, YES), (_mcp, UNASKED)])
def test_typing_your_own_name_is_adding_yourself(w, tool, path, own):
    with SessionLocal() as s:                    # a name matches only your own people
        s.get(m.TravelerIdentity, w.tid["ana"]).owner_id = w.uid["ana"]
        s.commit()
    path(w, tool, "ana", {"name": w.name("ana")})
    assert w.answer("ana") == own


def test_a_booking_is_a_yes_from_its_owner_only(w):
    def file(owner, *flew):
        trip = w.new_trip()
        with SessionLocal() as s:
            item = SimpleNamespace(owner_id=owner and w.uid[owner])
            committing._join_roster(s, trip, [SimpleNamespace(id=str(w.tid[n])) for n in flew],
                                    item)
            s.commit()
        return [w.answer(n, trip) for n in flew]
    assert file("ben", "ben", "cam") == [YES, UNASKED]
    assert file(None, "ben") == [UNASKED]                       # an open key: nobody known
    # Filing another booking doesn't answer for someone who already said no.
    trip = w.new_trip("ben")
    w.say("ben", "no", trip)
    with SessionLocal() as s:
        committing._join_roster(s, trip, [SimpleNamespace(id=w.tid["ben"])],
                                SimpleNamespace(owner_id=w.uid["ben"]))
        s.commit()
    assert w.answer("ben", trip) == NO


def test_a_trip_a_booking_starts_counts_its_capturer(w):
    with SessionLocal() as s:
        item = m.TravelItem(item_type="flight", schema_version="1.4.0", owner_id=w.uid["ben"],
                            canonical_key=f"pc:{w.tag}", source={}, extraction={}, status={})
        trip = m.Trip(name="Pc minted", owner_id=w.uid["ben"])
        s.add(trip)
        s.flush()
        committing._join_roster(s, trip.id, [committing._capturer_traveler(s, item)], item)
        s.commit()
        trip_id = trip.id
    assert w.answer("ben", trip_id) == YES


def test_taken_off_and_added_again_asks_again(w):
    trip = w.new_trip("ana", "ben")
    w.say("ben", "yes", trip)
    w.client.post(f"/trips/{trip}/travelers/{w.tid['ben']}/remove", headers=w.web["ana"])
    w.new_trip("ana", "ben")                     # still someone she travels with
    w.client.post(f"/trips/{trip}/travelers", headers=w.web["ana"],
                  data={"traveler_id": w.tid["ben"]})
    assert w.answer("ben", trip) == UNASKED


# ------------------------------------------------------------------ what others see
def test_before_the_yes_a_trip_of_two_reveals_nothing(w, tool, monkeypatch):
    from app.trips import discovery_jobs
    runs = []
    monkeypatch.setattr(discovery_jobs, "launch", lambda trip_id, **kw: runs.append(kw) or "r")
    trip = w.new_trip("ana", "ben")
    w.say("ana", "yes", trip)

    def run(n):
        runs.clear()
        w.client.post(f"/trips/{trip}/discover", headers=w.web[n])
        return runs[0]["discovery_profile"]

    prefs = w.snapshot(trip=trip)["trip_preferences"]
    assert prefs["not_included"] == [w.name("ben")]
    assert "Don't assume they have no allergies" in prefs["how_to_apply"]
    assert "ask everyone" in prefs["how_to_apply"]
    assert prefs["food"]["allergies"] == ["zz-ana"]
    hers = run("ana")
    assert SECRET not in json.dumps(hers) and hers["practical"]["mobility"] == "no_limits"
    assert SECRET not in json.dumps(tool("ana", mcp_server.get_trip, trip_id=trip))
    page = w.client.get(f"/trips/{trip}", headers=w.web["ana"]).text
    assert f"Not included: {w.name('ben')}." in page and SECRET not in page
    # His own run always has his own needs, with hers, who agreed.
    his = run("ben")
    assert set(his["food"]["allergies"].split("; ")) == {SECRET, "zz-ana"}
    assert his["practical"]["mobility"] == "limited"

    w.say("ben", "yes", trip)
    prefs = w.snapshot(trip=trip)["trip_preferences"]
    assert set(prefs["food"]["allergies"]) == {"zz-ana", SECRET}
    assert prefs["not_included"] == [] and "not_included" not in prefs["how_to_apply"]
    assert SECRET in run("ana")["food"]["allergies"]
    # And back: it stops counting at once.
    w.say("ben", "no", trip)
    assert SECRET not in json.dumps(w.snapshot(trip=trip)) + json.dumps(run("ana"))


def test_no_unanswered_and_nothing_saved_look_the_same(w, tool, monkeypatch):
    """Everything an editor can read about the trip, in each case, is identical."""
    from app.trips import discovery_jobs
    runs = []
    monkeypatch.setattr(discovery_jobs, "launch", lambda trip_id, **kw: runs.append(
        kw["discovery_profile"]) or "r")
    trip = w.new_trip("ana", "ben")

    def seen():
        runs.clear()
        w.client.post(f"/trips/{trip}/discover", headers=w.web["ana"])
        page = w.client.get(f"/trips/{trip}", headers=w.web["ana"]).text
        with SessionLocal() as s:
            file = archive.trip_section(s, s.get(m.User, w.uid["ana"]), s.get(m.Trip, trip))
        return {
            "snapshot": w.snapshot(trip=trip),
            "roster": w.client.get(f"/api/v1/trips/{trip}/travelers",
                                   headers=w.api["ana"]).json(),
            "shares": w.client.get(f"/api/v1/trips/{trip}/shares", headers=w.api["ana"]).json(),
            "mine": w.client.get(f"/api/v1/trips/{trip}/my-preferences",
                                 headers=w.api["ana"]).json(),
            "mcp": tool("ana", mcp_server.get_trip, trip_id=trip),
            "home": re.sub(r"\s+", " ", w.client.get("/", headers=w.web["ana"]).text),
            "page": page, "archive": file, "run": list(runs)}

    unanswered = seen()
    w.say("ben", "no", trip)
    assert w.answer("ben", trip) == NO
    assert seen() == unanswered
    with SessionLocal() as s:                                   # nothing saved, still a no
        s.query(m.DiscoveryProfile).filter_by(traveler_id=w.tid["ben"]).delete()
        s.commit()
    assert seen() == unanswered
    with SessionLocal() as s:                                   # nothing saved, unanswered
        s.get(m.TripTraveler, {"trip_id": trip, "traveler_id": w.tid["ben"]}).prefs_no_at = None
        s.commit()
    assert seen() == unanswered


def test_who_is_missing_is_said_even_when_nobody_who_counts_has_a_profile(w):
    trip = w.new_trip("cam", owner="cam")
    w.say("cam", "yes", trip)
    # All counted and nothing saved, by Cam or by a guest known only by name. It
    # says so in general and names nobody: not even that Cam has nothing.
    with SessionLocal() as s:
        extra = who.quick_add_guest(s, trip, f"Pc extra {w.tag}")
        s.commit()
        name, w.tid["extra"] = extra.display_name, extra.id     # cleaned up with the rest
    prefs = w.snapshot("cam", trip)["trip_preferences"]
    assert prefs["not_included"] == [] and prefs["food"]["allergies"] == []
    assert "ask everyone" in prefs["how_to_apply"]
    assert w.name("cam") not in str(prefs) and name not in str(prefs)
    page = w.client.get(f"/trips/{trip}", headers=w.web["cam"]).text
    assert "ask everyone.</p>" in page and "Not included" not in page
    with SessionLocal() as s:
        who.add_to_roster(s, trip, s.get(m.TravelerIdentity, w.tid["ben"]))
        s.commit()
    prefs = w.snapshot("cam", trip)["trip_preferences"]
    assert prefs["not_included"] == [w.name("ben")] and prefs["food"]["allergies"] == []


def test_a_viewer_isnt_told_who_isnt_included(w):
    trip = w.new_trip("ana", "ben")
    with SessionLocal() as s:
        s.add(m.TripMember(trip_id=trip, user_id=w.uid["cam"]))
        s.commit()
    assert w.snapshot("cam", trip)["trip_preferences"] is None
    page = w.client.get(f"/trips/{trip}", headers=w.web["cam"])
    assert page.status_code == 200
    assert "Not included" not in page.text and "my-preferences" not in page.text
    assert "ask everyone.</p>" not in page.text


KIT_WARNING = ("`not_included` names people who haven't agreed to share theirs. It isn't everyone "
               "whose needs you don't know: others may have saved nothing. So never assume anyone "
               "has no allergies or other needs: say so in what you write, and suggest asking "
               "everyone.")


@pytest.mark.parametrize("kit", ["itinerary", "food-and-drink", "events-and-activities",
                                 "trip-budget", "safety-and-transport"])
def test_every_kit_that_plans_for_people_says_what_isnt_known(kit):
    text = (ROOT / "research_kits" / kit / "SKILL.md").read_text(encoding="utf8")
    assert KIT_WARNING in " ".join(text.split())


def test_the_food_research_doesnt_read_nothing_saved_as_no_needs():
    from discover.resolvers.food import FoodResolver
    prompt = FoodResolver._prompt(None, SimpleNamespace(label="Pc town"), {}, [])
    assert "Allergies to flag (warn, do not exclude): none saved" in prompt
    assert "Dietary: none saved" in prompt and "needs they haven't saved" in prompt


# ------------------------------------------------------------------ answering
def test_only_the_person_can_answer(w):
    trip = w.new_trip("ben")
    url = f"/trips/{trip}/my-preferences"
    # The owner isn't travelling, the others can't see it: nobody can name Ben.
    for n in ("ana", "cam", "ada"):
        extra = {"traveler_id": w.tid["ben"], "for": w.tid["ben"]}
        assert w.client.post(f"{url}?for={w.tid['ben']}", headers=w.web[n],
                             data={"include": "yes", **extra}).status_code == 404
        assert w.client.put(f"/api/v1{url}", headers=w.api[n],
                            json={"include": True, **extra}).status_code == 404
        assert w.client.get(f"/api/v1{url}", headers=w.api[n]).status_code == 404
    assert w.answer("ben", trip) == UNASKED
    for bad in ("", "maybe", "YES"):
        assert w.say("ben", bad, trip).status_code == 404
    assert w.answer("ben", trip) == UNASKED


def test_the_api_answer_can_change_and_repeating_it_keeps_its_time(w):
    trip = w.new_trip("ana", "ben")
    url = f"/api/v1/trips/{trip}/my-preferences"
    assert w.client.get(url, headers=w.api["ben"]).json() == {"answer": None, "answered_at": None}
    first = w.client.put(url, headers=w.api["ben"], json={"include": True}).json()
    assert first["answer"] == "yes" and first["answered_at"]
    assert w.client.put(url, headers=w.api["ben"], json={"include": True}).json() == first
    assert w.client.put(url, headers=w.api["ben"], json={"include": False}).json()["answer"] == "no"


def test_two_answers_at_once_leave_one_of_them(w):
    trip = w.new_trip("ben")
    key = {"trip_id": trip, "traveler_id": w.tid["ben"]}
    # Both read the unanswered row before either writes.
    with SessionLocal() as one, SessionLocal() as two:
        ben = [s.get(m.TravelerIdentity, w.tid["ben"]) for s in (one, two)]
        user = [s.get(m.User, w.uid["ben"]) for s in (one, two)]
        assert all(s.get(m.TripTraveler, key) is not None for s in (one, two))
        one.commit(), two.commit()
        assert who.answer(one, trip, user[0], True)
        one.commit()
        assert who.answer(two, trip, user[1], False)
        two.commit()
        assert who.my_answer(two, trip, ben[1])["answer"] == "no"
    assert w.answer("ben", trip) == NO

    def say(include, start):
        with SessionLocal() as s:
            ident = s.get(m.TravelerIdentity, w.tid["ben"])
            who.my_answer(s, trip, ident)
            user = s.get(m.User, w.uid["ben"])
            s.commit()
            start.wait()
            assert who.answer(s, trip, user, include)
            s.commit()
    with ThreadPoolExecutor(2) as pool:
        for _ in range(25):
            with SessionLocal() as s:
                row = s.get(m.TripTraveler, key)
                row.prefs_yes_at = row.prefs_no_at = None
                s.commit()
            start = Barrier(2)
            for f in [pool.submit(say, inc, start) for inc in (True, False)]:
                f.result()
            assert w.answer("ben", trip) in (YES, NO)           # never both
    w.say("ben", "no", trip)
    assert w.answer("ben", trip) == NO


def test_answering_after_being_taken_off_finds_nothing(w):
    trip = w.new_trip("ben")
    with SessionLocal() as s:
        ident = s.get(m.TravelerIdentity, w.tid["ben"])
        held = s.get(m.TripTraveler, {"trip_id": trip, "traveler_id": ident.id})
        s.commit()                                              # read while still on it
        with SessionLocal() as other:
            who.remove_from_roster(other, trip, ident.id)
            other.commit()
        assert held is not None and who.answer(s, trip, s.get(m.User, w.uid["ben"]), True) is False


def test_a_row_holding_both_answers_is_a_no_everywhere(w):
    trip = w.new_trip("ana", "ben")
    now = datetime.now(timezone.utc)
    with SessionLocal() as s:                                   # as 5.3's first build left some
        row = s.get(m.TripTraveler, {"trip_id": trip, "traveler_id": w.tid["ben"]})
        row.prefs_yes_at, row.prefs_no_at = now, now - timedelta(seconds=1)
        s.commit()
    url = f"/api/v1/trips/{trip}/my-preferences"
    assert not _counts(w, trip)
    assert w.client.get(url, headers=w.api["ben"]).json()["answer"] == "no"
    assert w.as_user("ben", lambda s, u: archive.trip_section(s, u, s.get(m.Trip, trip))
                     )["my_preferences"]["answer"] == "no"
    r = w.client.put(url, headers=w.api["ben"], json={"include": False})
    assert r.json()["answer"] == "no" and w.answer("ben", trip) == NO


def _assistant_tokens(w, n):
    """What a connected assistant holds for someone: an OAuth token for /mcp,
    and a personal API token."""
    from app import oauth
    with SessionLocal() as s:
        user = s.get(m.User, w.uid[n])
        client = m.OAuthClient(id=f"pc-client-{w.tag}", name="Pc assistant",
                               redirect_uris=["https://assistant.example.test/cb"])
        grant = m.OAuthGrant(user_id=user.id, client_id=client.id, scope="yonder",
                             token_version=user.token_version,
                             expires_at=datetime.now(timezone.utc) + timedelta(days=1))
        s.add_all([client, grant])
        s.commit()
        access = oauth.issue_access(user, grant, "http://testserver/mcp")
        made = oauth.create_pat(s, user, name="Pc script")
        pat = next(v for v in (made if isinstance(made, tuple) else (made,))
                   if isinstance(v, str))
    return [{"Authorization": f"Bearer {t}"} for t in (access, pat)]


def test_an_assistants_token_cant_say_yes_for_the_person(w):
    w.new_trip("ana", "ben")
    for headers in _assistant_tokens(w, "ben"):
        trip = w.new_trip("ana", "ben")
        w.say("ben", "no", trip)
        assert w.client.get(f"/api/v1/trips/{trip}/my-preferences",
                            headers=headers).json()["answer"] == "no"      # it may read it
        assert w.client.put(f"/api/v1/trips/{trip}/my-preferences", headers=headers,
                            json={"include": True}).status_code == 403
        assert w.client.post(f"/trips/{trip}/my-preferences", headers=headers,
                             data={"include": "yes"}).status_code == 403
        assert w.answer("ben", trip) == NO
        # Nor by taking them off and adding them again, on the API or the web.
        for add in ("/api/v1/trips/{}/travelers", "/trips/{}/travelers"):
            with SessionLocal() as s:
                s.get(m.Trip, trip).owner_id = w.uid["ben"]
                who.remove_from_roster(s, trip, w.tid["ben"])
                s.commit()
            body = {"traveler_id": w.tid["ben"]}
            r = w.client.post(add.format(trip), headers=headers,
                              **({"json": body} if "api" in add else {"data": body}))
            assert r.status_code == 200 and w.answer("ben", trip) == UNASKED


def test_an_assistant_logging_a_booking_isnt_the_persons_yes(w, monkeypatch):
    trip = w.new_trip()
    with SessionLocal() as s:
        committing._join_roster(s, trip, [SimpleNamespace(id=w.tid["ben"])],
                                SimpleNamespace(owner_id=w.uid["ben"]), own_hand=False)
        s.commit()
    assert w.answer("ben", trip) == UNASKED
    # Both ways to press Log say whose hand it is.
    from app.review import jobs
    hands = []
    monkeypatch.setattr(jobs, "start", lambda kind, work, **kw: work(lambda *a: None) and "j")
    monkeypatch.setattr(committing, "commit_pending", lambda s, **kw: hands.append(
        kw["own_hand"]) or {"items": 0, "writes_ok": 0, "writes_failed": 0, "skipped": 0,
                            "plans": []})
    for headers in (w.api["ben"], *_assistant_tokens(w, "ben")):
        for path, body in (("/api/v1/review/commit", {"json": {"dry_run": False}}),
                           ("/review/commit", {"data": {"confirm": "1"}})):
            try:
                w.client.post(path, headers=headers, **body)
            except Exception:                                   # the faked job has no panel
                pass
    assert hands == [True, True, False, False, False, False]


def test_no_mcp_tool_answers(w):
    names = {t.name for t in mcp_server.mcp._tool_manager.list_tools()}
    assert not [n for n in names if "my_preferences" in n or "consent" in n]


def test_home_asks_about_trips_ahead_until_answered(w):
    ahead, over, off = (w.new_trip("ana", "ben"), w.new_trip("ben", days=-30),
                        w.new_trip("ben", cancelled_at=datetime.now(timezone.utc)))

    def asked(n="ben"):
        page = w.client.get("/", headers=w.web[n]).text
        return set(re.findall(r'action="/trips/([^/"]+)/my-preferences"', page))
    assert asked() == {ahead} and asked("ana") == {ahead} and asked("ada") == set()
    r = w.say("ben", "no", ahead, next="/")
    assert (r.status_code, r.headers["location"]) == (303, "/")
    assert asked() == set() and asked("ana") == {ahead}
    # Its page still offers the other answer, and asks about one that is over.
    page = w.client.get(f"/trips/{ahead}", headers=w.web["ben"]).text
    assert "Your preferences don't count on this trip." in page and "Yes, count them" in page
    assert "Count your preferences on this trip?" in w.client.get(
        f"/trips/{over}", headers=w.web["ben"]).text
    # Never a way to another site.
    r = w.say("ben", "yes", off, next="https://example.com/")
    assert r.headers["location"].startswith(f"/trips/{off}")


# ------------------------------------------------------------------ logins that come and go
def test_a_guest_counts_until_they_get_a_login_and_then_is_asked(w):
    trip = w.new_trip("gran")
    assert w.snapshot(trip=trip)["trip_preferences"]["food"]["allergies"] == ["zz-gran"]
    with SessionLocal() as s:
        authn.create_user(s, f"pc-gran-{w.tag}", "pw-invented", traveler_id=w.tid["gran"])
    prefs = w.snapshot(trip=trip)["trip_preferences"]
    assert prefs["not_included"] == [w.name("gran")] and prefs["food"]["allergies"] == []


def _link(w, n, traveler_id):
    r = w.client.post(f"/users/{w.uid[n]}/traveler", headers=w.web["ada"],
                      data={"traveler_id": traveler_id})
    assert r.status_code == 303 and "err=" not in r.headers["location"]


def _counts(w, trip):
    """Does Ben's traveller count on this trip? Checked both ways an editor sees it."""
    prefs = w.snapshot(trip=trip)["trip_preferences"]
    counts = SECRET in prefs["food"]["allergies"]
    assert counts != (w.name("ben") in prefs["not_included"])
    return counts


def test_unlinking_a_login_never_opens_the_profile_it_left(w):
    said_yes, said_no, unanswered = (w.new_trip("ben") for _ in range(3))
    w.say("ben", "yes", said_yes)
    w.say("ben", "no", said_no)
    _link(w, "ben", w.tid["ben"])                               # no change changes nothing
    assert w.answer("ben", said_yes) == YES
    _link(w, "ben", "none")
    assert [_counts(w, t) for t in (said_yes, said_no, unanswered)] == [True, False, False]
    new = w.new_trip("ben")                                     # nor on a trip they join later
    assert not _counts(w, new)

    # Whoever looks after the traveller is told, saves it, and it is their entry.
    page = f"/trips/settings/discovery-profile?for={w.tid['ben']}"
    assert "Another account kept the preferences" in w.client.get(
        page, headers=w.web["ada"]).text
    assert not _counts(w, new)                                  # looking isn't saving
    r = w.client.post(page, headers=w.web["ada"], data={"allergies": SECRET})
    assert r.status_code == 200 and "Another account" not in r.text
    assert SECRET in r.text                                     # her own entry now
    assert all(_counts(w, t) for t in (said_yes, unanswered, new, w.new_trip("ben")))
    assert not _counts(w, said_no)                              # his no outlives her save

    # Linked again, they are asked wherever they hadn't said no.
    _link(w, "ben", w.tid["ben"])
    trips = (said_yes, said_no, unanswered, new)
    assert [w.answer("ben", t) for t in trips] == [UNASKED, NO, UNASKED, UNASKED]
    w.client.post("/trips/settings/discovery-profile", headers=w.web["ben"],
                  data={"allergies": SECRET})
    assert not any(_counts(w, t) for t in trips)
    _link(w, "ben", "none")
    assert not any(_counts(w, t) for t in (*trips, w.new_trip("ben")))


def test_whoever_looks_after_a_traveller_never_sees_what_the_person_entered(w):
    page = f"/trips/settings/discovery-profile?for={w.tid['ben']}"

    def stored():
        with SessionLocal() as s:
            return s.query(m.DiscoveryProfile).filter_by(traveler_id=w.tid["ben"]).one().values
    before = stored()
    _link(w, "ben", "none")
    seen = w.client.get(page, headers=w.web["ada"]).text
    assert SECRET not in seen and "Saving replaces it" in seen
    assert re.search(r'<option value="no_limits" selected', seen)     # his says "limited"
    # Linking first keeps it, for him alone.
    _link(w, "ben", w.tid["ben"])
    assert stored() == before
    assert SECRET in w.client.get("/trips/settings/discovery-profile", headers=w.web["ben"]).text
    # Saving replaces all of it.
    _link(w, "ben", "none")
    w.client.post(page, headers=w.web["ada"], data={"allergies": "zz-hers"})
    assert SECRET not in json.dumps(stored()) and stored()["food"]["allergies"] == "zz-hers"
    assert stored()["practical"]["mobility"] == "no_limits"


def test_a_second_account_is_never_linked_to_a_traveller(w, capsys):
    from app import cli
    ben, before = w.tid["ben"], w.tid["cam"]

    def accounts():
        with SessionLocal() as s:
            return {u.id for u in s.query(m.User).filter_by(traveler_id=ben)}
    r = w.client.post(f"/users/{w.uid['cam']}/traveler", headers=w.web["ada"],
                      data={"traveler_id": ben})
    assert "already+linked" in r.headers["location"]
    r = w.client.post("/users/create", headers=w.web["ada"], data={
        "username": f"pc-two-{w.tag}", "password": "pw-invented", "traveler_id": ben})
    assert "already+linked" in r.headers["location"]
    assert cli.main(["link-traveler", f"pc-cam-{w.tag}", str(ben)]) == 1
    assert cli.main(["create-user", f"pc-two-{w.tag}", "--password", "pw-invented",
                     "--traveler", str(ben)]) == 1
    assert "already linked to" in capsys.readouterr().out
    assert accounts() == {w.uid["ben"]}
    with SessionLocal() as s:
        assert s.get(m.User, w.uid["cam"]).traveler_id == before
        s.get(m.User, w.uid["cam"]).traveler_id = ben           # a pair from before 5.3
        s.commit()
    _link(w, "cam", ben)                                        # saved as it is, it stays
    assert accounts() == {w.uid["ben"], w.uid["cam"]}


def test_a_traveller_with_a_login_cant_become_a_placeholder_guest(w):
    from fastapi import FastAPI

    from app.admin import mount_admin
    only_admin = FastAPI()                                      # the app mounts it at startup
    mount_admin(only_admin, engine)
    client = TestClient(only_admin, follow_redirects=False)

    def save(n, **extra):
        return client.post(f"/admin/traveler-identity/edit/{w.tid[n]}",
                           data={"display_name": w.name(n), "kind": "guest", **extra})

    def generic(n):
        with SessionLocal() as s:
            return s.get(m.TravelerIdentity, w.tid[n]).generic
    r = save("ben", generic="y")
    assert r.status_code == 400 and "has a login" in r.text and not generic("ben")
    assert save("ben").status_code == 302
    assert save("gran", generic="y").status_code == 302 and generic("gran")


def test_with_sign_in_off_nobody_is_asked_or_missing(w, monkeypatch):
    trip, no = w.new_trip("ben"), w.new_trip("ben")
    w.say("ben", "no", no)
    monkeypatch.setattr(settings, "auth_required", False)
    with SessionLocal() as s:
        ident = s.get(m.TravelerIdentity, w.tid["ben"])
        assert who.preference_split(s, trip) == ([ident], [])
        assert who.preference_split(s, no) == ([], [])          # a no still holds
        assert who.my_answer(s, trip, ident) is None
        assert who.unanswered_trips(s, ident) == set()
        assert who.answer(s, trip, s.get(m.User, w.uid["ben"]), True) is False
    page = w.client.get(f"/trips/{trip}").text
    assert "Not included" not in page and "my-preferences" not in page


def test_two_people_linked_one_after_the_other(w):
    bens, cams = w.new_trip("ben"), w.new_trip("ben")
    w.say("ben", "yes", bens)
    _link(w, "ben", "none")
    _link(w, "cam", w.tid["ben"])                               # Ben's yes isn't Cam's
    assert not _counts(w, bens) and not _counts(w, cams)
    # Cam's yes shares what is Cam's: nothing yet, and never what Ben entered.
    w.say("cam", "yes", cams)
    prefs = w.snapshot(trip=cams)["trip_preferences"]
    assert prefs["not_included"] == [] and prefs["food"]["allergies"] == []
    _link(w, "cam", "none")
    assert not any(_counts(w, t) for t in (bens, cams, w.new_trip("ben")))
    # With a profile saved it is Cam's, and Cam's yes holds after them.
    _link(w, "cam", w.tid["ben"])
    w.client.patch("/api/v1/me/discovery-profile", headers=w.api["cam"],
                   json={"food": {"allergies": SECRET}})
    w.say("cam", "yes", cams)
    _link(w, "cam", "none")
    assert [_counts(w, t) for t in (bens, cams, w.new_trip("ben"))] == [False, True, False]


def test_only_the_account_whose_profile_it_is_sees_it(w, tool, monkeypatch):
    """An admin can link their own account to someone's old traveller."""
    from app.trips import discovery_jobs
    runs = []
    monkeypatch.setattr(discovery_jobs, "launch", lambda trip_id, **kw: runs.append(kw) or "r")
    trip = w.new_trip("ben", owner="ada")
    me = "/api/v1/me/discovery-profile"

    def seen(n):
        runs.clear()
        w.client.post(f"/trips/{trip}/discover", headers=w.web[n])
        return {k: SECRET in v for k, v in {
            "page": w.client.get("/trips/settings/discovery-profile", headers=w.web[n]).text,
            "api": w.client.get(me, headers=w.api[n]).text,
            "editor": w.client.get(f"{me}/editor", headers=w.api[n]).text,
            "mcp": json.dumps(tool(n, mcp_server.get_discovery_profile)),
            "trip": json.dumps(w.snapshot(n, trip)),
            "run": json.dumps([r["discovery_profile"] for r in runs]),
            "archive": json.dumps(w.as_user(n, archive.discovery_section))}.items()}
    assert all(seen("ben").values()), "the test reads every place Ben sees it"
    _link(w, "ben", "none")
    _link(w, "ada", "none")
    _link(w, "ada", w.tid["ben"])
    w.say("ada", "yes", trip)
    assert not any(seen("ada").values())
    assert "Saving replaces it" in w.client.get("/trips/settings/discovery-profile",
                                               headers=w.web["ada"]).text
    for url in (me, f"{me}/editor"):
        assert "Another account" in w.client.get(url, headers=w.api["ada"]).json()["notice"]
    # Only Ben gets it back, untouched.
    _link(w, "ada", "none")
    _link(w, "ben", w.tid["ben"])
    assert all(seen("ben").values())
    assert w.client.get(me, headers=w.api["ben"]).json()["notice"] is None
    # A PATCH by another account changes a blank profile, not Ben's, and replaces it.
    _link(w, "ben", "none")
    _link(w, "ada", w.tid["ben"])
    r = w.client.patch(me, headers=w.api["ada"], json={"notes": "zz-hers"}).json()
    assert r["notice"] is None and r["values"]["food"]["allergies"] == ""
    assert r["values"]["practical"]["mobility"] == "no_limits"
    _link(w, "ada", "none")
    _link(w, "ben", w.tid["ben"])
    r = w.client.get(me, headers=w.api["ben"])
    assert "zz-hers" not in r.text and SECRET not in r.text and r.json()["notice"]


@pytest.mark.parametrize("linked_since", [False, True])
def test_deleting_an_account_takes_the_profile_it_left_behind(w, linked_since):
    trip = w.new_trip("ana", "ben")
    w.say("ben", "yes", trip)
    _link(w, "ben", "none")
    if linked_since:
        _link(w, "cam", w.tid["ben"])
    with SessionLocal() as s:
        account_purge.purge(s, w.uid["ben"])
        s.commit()
        assert not s.query(m.DiscoveryProfile).filter_by(traveler_id=w.tid["ben"]).count()
        mark = s.get(m.TravelerIdentity, w.tid["ben"]).profile_user_id
    assert mark == (w.uid["cam"] if linked_since else None)
    assert w.answer("ben", trip) == UNASKED


def test_a_late_answer_doesnt_stand_for_whoever_is_linked_since(w):
    trip = w.new_trip("ben")
    with SessionLocal() as s:                                   # Ben's request, under way
        ben, ident = s.get(m.User, w.uid["ben"]), s.get(m.TravelerIdentity, w.tid["ben"])
        s.commit()
        _link(w, "ben", "none")
        _link(w, "cam", w.tid["ben"])
        assert who.answer(s, trip, ben, True) is False
        s.commit()
        assert w.answer("ben", trip) == UNASKED
        other = w.new_trip()                                    # nor by adding himself late
        who.add_to_roster(s, other, ident, by=ben)
        s.commit()
        assert w.answer("ben", other) == UNASKED


def test_an_answer_and_a_relink_at_once(w):
    """Whichever comes first, Ben's yes is never on Cam's traveller."""
    _link(w, "cam", "none")
    for _ in range(15):
        trip, start = w.new_trip("ben"), Barrier(2)

        def move():
            start.wait()
            _link(w, "ben", "none")
            _link(w, "cam", w.tid["ben"])

        def say():
            start.wait()
            for _ in range(6):
                w.say("ben", "yes", trip)
        with ThreadPoolExecutor(2) as pool:
            for f in [pool.submit(move), pool.submit(say)]:
                f.result()
        assert w.answer("ben", trip) == UNASKED
        _link(w, "cam", "none")
        _link(w, "ben", w.tid["ben"])


def test_two_links_at_once_leave_one_account(w):
    def fresh(i):
        with SessionLocal() as s:
            t = m.TravelerIdentity(display_name=f"{w.name('both')} {i}", kind="guest")
            s.add(t)
            s.commit()
            w.tid[f"both{i}"] = t.id
            return t.id

    def link(n, tid):
        with SessionLocal() as s:
            user = s.get(m.User, w.uid[n])
            s.commit()
            start.wait()
            authn.link_traveller(s, user, tid)
            s.commit()

    def create(i, tid):
        with SessionLocal() as s:
            start.wait()
            w.uid[f"new{i}"] = authn.create_user(s, f"pc-new{i}-{w.tag}", "pw-invented",
                                                 traveler_id=tid).id
    for i in range(12):
        tid, start = fresh(i), Barrier(3)
        with ThreadPoolExecutor(3) as pool:
            refused = [f.exception() for f in (
                pool.submit(link, "ben", tid), pool.submit(link, "cam", tid),
                pool.submit(create, i, tid))]
        assert sorted(type(e).__name__ for e in refused) == [
            "NoneType", "TravellerTaken", "TravellerTaken"]
        with SessionLocal() as s:
            assert s.query(m.User).filter_by(traveler_id=tid).count() == 1


def test_every_way_to_link_marks_the_profile(w):
    from app import cli

    def marked(tid):
        with SessionLocal() as s:
            return s.get(m.TravelerIdentity, tid).profile_user_id is not None
    assert not marked(w.tid["gran"])
    with SessionLocal() as s:
        authn.create_user(s, f"pc-gran-{w.tag}", "pw-invented", traveler_id=w.tid["gran"])
    assert marked(w.tid["gran"])
    # By a new name of their own, by an admin's approval, and from the shell.
    _link(w, "ben", "none")
    w.client.post("/account/traveller", headers=w.web["ben"],
                  data={"new_traveler": w.name("own"), "next": "/"})
    with SessionLocal() as s:
        w.tid["own"] = s.get(m.User, w.uid["ben"]).traveler_id
    assert w.tid["own"] and marked(w.tid["own"])

    def fresh(n):
        with SessionLocal() as s:
            t = m.TravelerIdentity(display_name=w.name(n), kind="guest")
            s.add(t)
            s.commit()
            w.tid[n] = t.id
            return t.id
    asked, shell = fresh("asked"), fresh("shell")
    _link(w, "cam", "none")
    with SessionLocal() as s:
        s.get(m.User, w.uid["cam"]).requested_traveler_id = asked
        s.commit()
    w.client.post(f"/users/{w.uid['cam']}/traveler/approve", headers=w.web["ada"])
    assert marked(asked)
    assert cli.main(["link-traveler", f"pc-cam-{w.tag}", str(shell)]) == 0
    assert marked(shell)


def test_closing_an_account_doesnt_make_it_count_and_deleting_it_clears_the_answer(w):
    trip = w.new_trip("ana", "ben")
    w.say("ben", "no", trip)
    with SessionLocal() as s:
        s.get(m.User, w.uid["ben"]).is_active = False
        s.commit()
    assert w.snapshot(trip=trip)["trip_preferences"]["not_included"] == [
        w.name("ana"), w.name("ben")]
    with SessionLocal() as s:
        account_purge.purge(s, w.uid["ben"])
        s.commit()
    assert w.answer("ben", trip) == UNASKED
    # An ordinary guest now: nothing is kept, so nobody is missing.
    assert w.snapshot(trip=trip)["trip_preferences"]["not_included"] == [w.name("ana")]


# ------------------------------------------------------------------ copies, archive, upgrade
def test_the_archive_holds_only_the_persons_own_answer(w):
    trip = w.new_trip("ana", "ben")
    w.say("ben", "no", trip)

    def mine(n):
        return w.as_user(n, lambda s, u: archive.trip_section(s, u, s.get(m.Trip, trip))
                         )["my_preferences"]
    assert mine("ana") == {"answer": None, "answered_at": None}
    assert mine("ben")["answer"] == "no" and mine("ben")["answered_at"].endswith("Z")
    with SessionLocal() as s:
        who.remove_from_roster(s, trip, w.tid["ana"])
        s.commit()
    assert mine("ana") is None


def test_the_upgrade_keeps_people_with_a_login_counted_once(tmp_path):
    url = f"sqlite:///{tmp_path / 'up.db'}"

    def alembic(*args):
        r = subprocess.run([sys.executable, "-m", "alembic", *args], cwd=ROOT, text=True,
                           env={**os.environ, "TX_DATABASE_URL": url}, capture_output=True)
        assert r.returncode == 0, r.stderr[-2000:]
    alembic("upgrade", "head")
    alembic("downgrade", "0067")                                # as 5.2 left it
    db = sa.create_engine(url)
    with db.begin() as c:
        assert "prefs_yes_at" not in {x["name"] for x in
                                      sa.inspect(c).get_columns("trip_travelers")}
        c.execute(sa.text("INSERT INTO users (id, username, auth_source, is_admin, is_active, "
                          "traveler_id, created_at) VALUES "
                          "('u', 'pc-up', 'local', 0, 1, 1, '2031-01-01'), "
                          "('v', 'pc-v', 'local', 0, 1, 3, '2031-01-01'), "
                          "('x', 'pc-x', 'local', 0, 1, 3, '2031-01-01')"))
        c.execute(sa.text("INSERT INTO traveler_identities (id, display_name, kind) VALUES "
                          "(1, 'Pc linked', 'guest'), (2, 'Pc guest', 'guest'), (3, 'Pc pair', 'guest')"))
        c.execute(sa.text("INSERT INTO trip_travelers (trip_id, traveler_id, role) "
                          "VALUES ('t', 1, 'companion'), ('t', 2, 'companion')"))

    def answers():
        with db.begin() as c:
            return {t: (yes is not None, no is not None) for t, yes, no in c.execute(sa.text(
                "SELECT traveler_id, prefs_yes_at, prefs_no_at FROM trip_travelers"))}
    def marks():
        with db.begin() as c:
            return {i: v for i, v in c.execute(sa.text(
                "SELECT id, profile_user_id FROM traveler_identities"))}
    alembic("upgrade", "head")
    assert answers() == {1: (True, False), 2: (False, False)}
    assert marks() == {1: "u", 2: None, 3: None}              # two accounts share the third
    # Run again after a "no": it stays a no.
    with db.begin() as c:
        c.execute(sa.text("UPDATE trip_travelers SET prefs_yes_at = NULL, "
                          "prefs_no_at = '2031-01-02' WHERE traveler_id = 1"))
    alembic("stamp", "0067")
    alembic("upgrade", "head")
    assert answers() == {1: (False, True), 2: (False, False)}
    db.dispose()
