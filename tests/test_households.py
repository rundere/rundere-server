"""SPEC-16: households. Who is in one and who manages it; invitations that tell
the inviter nothing about accounts; one account, one household; and what being
in one shows: names and usernames, never a trip. All data is invented."""
import logging
import re
import sys
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from app import account_purge, archive, authn, demo, households, oauth, scope, trip_sharing  # noqa: E402
from app import models as m  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402

from tests.test_two_accounts import NOT_PERSONAL  # noqa: E402

m.Base.metadata.create_all(engine)
PAGE = "/settings/household"
NAMES = ("ana", "ben", "cam", "sam", "gone", "leaving", "ada")


class World:
    """Ana, Ben and Cam have travellers; Sam has none; Gone is closed, Leaving is
    waiting to be deleted, and Ada is a server admin. Nobody shares a trip."""

    def __init__(self):
        self.tag = uuid.uuid4().hex[:6]
        self.ids, self.heads, self.travellers = {}, {}, {}
        with SessionLocal() as s:
            for i, n in enumerate(NAMES):
                u = m.User(username=self.name(n), email=self.mail(n), auth_source="local",
                           is_admin=n == "ada", is_active=n != "gone")
                if n == "leaving":
                    u.deletion_due_at = datetime.now(timezone.utc) + timedelta(days=3)
                s.add(u)
                s.flush()
                if n in ("ana", "ben", "cam"):
                    t = m.TravelerIdentity(display_name=f"Hh {n.title()} {self.tag}",
                                           kind="guest", owner_id=u.id)
                    s.add(t)
                    s.flush()
                    u.traveler_id = self.travellers[n] = t.id
                self.ids[n] = u.id
                self.heads[n] = {"Cookie": f"{settings.auth_cookie_name}="
                                           f"{authn.issue_web_token(u)}"}
            s.commit()
        self.client = TestClient(app, follow_redirects=False)

    def name(self, who):
        return f"hh-{who}-{self.tag}"

    def mail(self, who):
        return f"hh-{who}-{self.tag}@example.test"

    def post(self, who, path, /, **data):
        return self.client.post(f"{PAGE}/{path}", headers=self.heads[who], data=data)

    def page(self, who):
        r = self.client.get(PAGE, headers=self.heads[who])
        assert r.status_code == 200
        return r.text

    def create(self, who="ana", name="Tester family"):
        r = self.post(who, "create", name=name)
        assert r.status_code == 303, r.text
        return r

    def invitation(self, who):
        with SessionLocal() as s:
            return [r["id"] for r in households.incoming(s, s.get(m.User, self.ids[who]))]

    def join(self, *people, by="ana"):
        for who in people:
            self.post(by, "invite", who=self.name(who))
            assert self.post(who, f"invitations/{self.invitation(who)[-1]}/accept"
                             ).status_code == 303
            assert self.role(who) == "member"

    def member(self, who):
        with SessionLocal() as s:
            return s.get(m.HouseholdMember, self.ids[who])

    def role(self, who):
        row = self.member(who)
        return row and row.role

    def log(self, who):
        with SessionLocal() as s:
            return [(e.action, e.actor_id) for e in s.query(m.AccountEvent)
                    .filter_by(user_id=self.ids[who]).order_by(m.AccountEvent.at)]

    def asks(self, what, *args, who):
        with SessionLocal() as s:
            return what(s, s.get(m.User, self.ids[who]), *args)


@pytest.fixture
def w(monkeypatch):
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "auth_cookie_secure", False)
    monkeypatch.setattr(settings, "public_base_url", "")
    # SQLite reuses ids: an account another file left linked to a deleted
    # traveller would turn up as one of ours, on our trips.
    with SessionLocal() as s:
        s.query(m.User).filter(m.User.traveler_id.isnot(None), m.User.traveler_id.notin_(
            s.query(m.TravelerIdentity.id))).update({"traveler_id": None},
                                                    synchronize_session=False)
        s.commit()
    world = World()
    yield world
    ids = list(world.ids.values())
    with SessionLocal() as s:
        homes = {r[0] for r in s.query(m.HouseholdMember.household_id)
                 .filter(m.HouseholdMember.user_id.in_(ids))}
        s.query(m.HouseholdInvite).filter(m.HouseholdInvite.created_by.in_(ids)
                                          ).delete(synchronize_session=False)
        s.query(m.HouseholdMember).filter(m.HouseholdMember.user_id.in_(ids)
                                          ).delete(synchronize_session=False)
        s.query(m.Household).filter(m.Household.id.in_(homes)).delete(synchronize_session=False)
        for M, col in ((m.AccountEvent, "user_id"), (m.Trip, "owner_id"),
                       (m.TravelerIdentity, "owner_id"), (m.PersonalApiToken, "user_id"),
                       (m.User, "id")):
            s.query(M).filter(getattr(M, col).in_(ids)).delete(synchronize_session=False)
        # By id too: a purged account's traveller stays, ownerless, and a lone
        # traveller changes how other files' bookings resolve.
        s.query(m.TravelerIdentity).filter(m.TravelerIdentity.id.in_(
            world.travellers.values())).delete(synchronize_session=False)
        s.query(m.TripTraveler).filter(m.TripTraveler.traveler_id.in_(
            world.travellers.values())).delete(synchronize_session=False)
        s.commit()


def _err(r):
    assert r.status_code == 303
    return "err=" in r.headers["location"]


# ------------------------------------------------------------------ joining
def test_create_invite_and_join(w):
    w.create()
    assert w.role("ana") == "manager"
    w.post("ana", "invite", who=w.name("ben"))
    home = w.client.get("/", headers=w.heads["ben"]).text
    assert "Tester family" in home and w.name("ana") in home
    assert w.role("ben") is None                              # nothing until he says yes
    invite = w.invitation("ben")[0]
    for _ in range(2):                                        # twice is safe
        assert not _err(w.post("ben", f"invitations/{invite}/accept"))
    assert w.role("ben") == "member"
    assert w.name("ben") in w.page("ana") and w.name("ana") in w.page("ben")
    assert ("household_joined", w.ids["ben"]) in w.log("ben")


@pytest.mark.parametrize("name", ["", "   ", "x" * 81, "two\nlines"])
def test_a_household_needs_a_plain_name(w, name):
    assert _err(w.post("ana", "create", name=name))
    assert w.role("ana") is None


def test_text_people_type_is_never_markup(w):
    w.create(name="<script>alert(1)</script>")
    w.post("ana", "invite", who="<img src=x>")
    page = w.page("ana")
    assert "<script>alert" not in page and "<img src=x>" not in page


def _waiting_rows(w, who="ana"):
    """What the manager's page shows for each invitation, by the text typed."""
    part = w.page(who).split("Waiting for an answer</h3>", 1)[-1].split("</ul>", 1)[0]
    rows = {}
    for li in re.findall(r"<li.*?</li>", part, re.S):
        typed = re.search(r"overflow-wrap:anywhere\">(.*?)\s*<span", li, re.S)[1]
        rows[typed] = re.sub(r"[0-9a-f]{8}-[0-9a-f-]{27}", "ID", li).replace(typed, "TYPED")
    return rows


@pytest.mark.parametrize("target", ["ben", "cam", "gone", "leaving", "ana", "sam"])
def test_the_manager_learns_nothing_about_the_account(w, target):
    """Ben is free, Cam manages another household, Sam is already a member here."""
    w.create()
    w.join("sam")
    w.create("cam", "Another family")
    nobody = w.post("ana", "invite", who="made-up")
    for typed in (w.name(target), w.mail(target)):
        r = w.post("ana", "invite", who=typed)
        assert r.headers["location"] == nobody.headers["location"]
        rows = _waiting_rows(w)
        assert rows[typed] == rows["made-up"]
    if target == "ben":                                       # nor when they say no
        w.post("ben", f"invitations/{w.invitation('ben')[0]}/decline")
        assert _waiting_rows(w) == rows and not w.invitation("ben")


def test_a_no_outlasts_asking_again_and_starting_over(w):
    w.create()
    w.post("ana", "invite", who=w.name("ben"))
    w.post("ben", f"invitations/{w.invitation('ben')[0]}/decline")
    with SessionLocal() as s:
        row = s.query(m.HouseholdInvite).filter_by(typed=w.name("ben")).one().id
    w.post("ana", f"invites/{row}/cancel")
    for typed in (w.name("ben"), w.mail("ben")):
        w.post("ana", "invite", who=typed)
        assert w.invitation("ben") == []
    w.post("ana", "close")
    w.create(name="Second try")
    w.post("ana", "invite", who=w.name("ben"))
    assert w.invitation("ben") == []


def test_an_invitation_ends(w):
    w.create()
    w.join("cam")
    w.post("ana", f"members/{w.ids['cam']}/manager")

    def asked(by="ana"):
        w.post(by, "invite", who=w.name("ben"))
        return w.invitation("ben")[0]

    def refused(invite):
        assert w.invitation("ben") == [] and _err(w.post("ben", f"invitations/{invite}/accept"))
        assert w.role("ben") is None

    invite = asked()
    w.post("ana", f"invites/{invite}/cancel")
    refused(invite)
    invite = asked()
    with SessionLocal() as s:
        s.get(m.HouseholdInvite, invite).expires_at = datetime.now(timezone.utc)
        s.commit()
    refused(invite)
    with SessionLocal() as s:
        households.expire_due(s)
        assert s.get(m.HouseholdInvite, invite) is None
    invite = asked("cam")                                     # its sender steps down
    w.post("cam", "step-down")
    refused(invite)
    invite = asked()                                          # the household closes
    w.post("ana", "close")
    assert w.invitation("ben") == []
    assert _err(w.post("ben", f"invitations/{invite}/accept"))


def test_another_manager_can_revive_an_invitation_whose_sender_is_closed(w):
    w.create()
    w.join("cam")
    w.post("ana", f"members/{w.ids['cam']}/manager")
    w.post("cam", "invite", who=w.name("ben"))
    with SessionLocal() as s:
        s.get(m.User, w.ids["cam"]).is_active = False
        s.commit()
    assert w.invitation("ben") == []
    w.post("ana", "invite", who=w.name("ben"))
    assert len(w.invitation("ben")) == 1


def test_there_is_a_limit_that_cancelling_and_closing_dont_reset(w):
    w.create()
    for i in range(households.MAX_LIVE):
        assert not _err(w.post("ana", "invite", who=f"made-up-{i}"))
    with SessionLocal() as s:
        row = s.query(m.HouseholdInvite).filter_by(typed="made-up-0").one().id
    w.post("ana", f"invites/{row}/cancel")
    assert _err(w.post("ana", "invite", who="one-more")) and _err(w.post("ana", "link"))
    w.post("ana", "close")
    w.create()
    assert _err(w.post("ana", "invite", who="one-more"))


def _make_managers(w, *people):
    w.join(*people)
    for who in people:
        w.post("ana", f"members/{w.ids[who]}/manager")


def test_a_no_stays_with_every_manager_who_asked(w):
    """Cam asks after Ana did. Whichever order the "no" comes in, neither can ask
    again by starting another household, and the list shows the name once."""
    for early in (True, False):
        w.create()
        _make_managers(w, "cam")
        w.post("ana", "invite", who=w.name("ben"))
        if early:
            w.post("ben", f"invitations/{w.invitation('ben')[0]}/decline")
        w.post("cam", "invite", who=w.name("ben"))
        if not early:
            w.post("ben", f"invitations/{w.invitation('ben')[0]}/decline")
        assert list(_waiting_rows(w)) == [w.name("ben")]
        w.post("ana", "leave")
        w.create(name="Second try")
        w.post("ana", "invite", who=w.name("ben"))
        assert w.invitation("ben") == []
        w.post("cam", "close")
        w.create("cam", "Third try")
        w.post("cam", "invite", who=w.name("ben"))
        assert w.invitation("ben") == []
        w.post("ana", "close")
        w.post("cam", "close")
        with SessionLocal() as s:
            s.query(m.HouseholdInvite).filter(m.HouseholdInvite.created_by.in_(
                [w.ids["ana"], w.ids["cam"]])).delete(synchronize_session=False)
            s.commit()


@pytest.mark.parametrize("end", ["step-down", "purge", "cancel"])
def test_a_no_and_no_answer_look_the_same_when_a_sender_goes(w, end):
    """Ben said no, Sam hasn't answered, and nobody is called made-up. Both
    managers asked for the first of each pair, only Ana for the second."""
    w.create()
    _make_managers(w, "cam")
    both, one = (w.name("ben"), w.name("sam"), "made-up"), (w.mail("ben"), w.mail("sam"), "made-up-2")
    for typed in (*both, *one):
        w.post("ana", "invite", who=typed)
    w.post("ben", f"invitations/{w.invitation('ben')[0]}/decline")
    for typed in both:
        w.post("cam", "invite", who=typed)
    before = _waiting_rows(w, "cam")
    assert set(before) == {*both, *one} and len(set(before.values())) == 1
    if end == "step-down":
        w.post("ana", "step-down")
    elif end == "purge":
        _purge(w, "ana")
    else:
        with SessionLocal() as s:
            ids = {r.typed: r.id for r in households.waiting(s, w.member("cam").household_id)}
        for typed in one:
            w.post("cam", f"invites/{ids[typed]}/cancel")
    assert set(_waiting_rows(w, "cam")) == set(both)
    if end != "cancel":
        assert len(w.invitation("sam")) == 1                  # Cam's asking goes on


def test_a_yes_takes_the_name_off_the_list_for_every_sender(w):
    w.create()
    _make_managers(w, "cam")
    for by in ("ana", "cam"):
        w.post(by, "invite", who=w.name("ben"))
    w.post("ben", f"invitations/{w.invitation('ben')[0]}/accept")
    assert w.role("ben") == "member" and "Waiting for an answer" not in w.page("ana")


def test_a_no_outlasts_the_senders_account(w):
    w.create()
    _make_managers(w, "cam")
    w.post("ana", "invite", who=w.name("ben"))
    w.post("ben", f"invitations/{w.invitation('ben')[0]}/decline")
    w.post("ana", "invite", who=w.name("sam"))
    _purge(w, "ana")
    assert w.invitation("sam") == []                          # it ended with its sender
    for typed in (w.name("ben"), w.mail("ben")):
        w.post("cam", "invite", who=typed)
        assert w.invitation("ben") == []
    w.post("cam", "invite", who=w.name("sam"))
    assert len(w.invitation("sam")) == 1                      # no "no" was made up for Sam
    with SessionLocal() as s:
        assert not [r for r in s.query(m.HouseholdInvite)
                    if w.ids["ana"] in (r.created_by, r.user_id)]


def test_two_managers_asking_the_same_people_use_one_place_each(w):
    w.create()
    _make_managers(w, "cam")                                  # Cam's own invitation is the first
    for i in range(households.MAX_LIVE - 1):
        assert not _err(w.post("ana", "invite", who=f"made-up-{i}"))
    assert _err(w.post("cam", "invite", who="one-more"))
    assert not _err(w.post("cam", "invite", who="made-up-0"))


def test_a_real_account_costs_the_same_queries_as_a_made_up_one(w):
    from sqlalchemy import event
    w.create()
    w.join("sam")
    w.create("cam", "Another family")
    w.post("ana", "invite", who=w.name("ben"))
    w.post("ben", f"invitations/{w.invitation('ben')[0]}/decline")
    seen: list[str] = []

    def note(conn, cursor, statement, *rest):
        seen.append(statement)
    event.listen(engine, "before_cursor_execute", note)
    try:
        def asked(typed):
            with SessionLocal() as s:
                user = s.get(m.User, w.ids["ana"])
                seen.clear()
                households.invite(s, user, typed)
                return list(seen)
        nobody = asked("made-up")
        assert len(nobody) > 5
        for who in ("ben", "cam", "sam", "gone", "ana"):      # said no, elsewhere, here, closed
            assert asked(w.mail(who)) == nobody, who
    finally:
        event.remove(engine, "before_cursor_execute", note)


# ------------------------------------------------------------------ one-time links
def _link(w, who="ana"):
    r = w.post(who, "link")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    return re.search(r"/household/join#([\w-]+)", r.text)[1]


def test_a_link_is_used_once_and_kept_only_as_a_hash(w, caplog):
    caplog.set_level(logging.DEBUG)
    w.create()
    code = _link(w)
    assert code not in w.page("ana")
    with SessionLocal() as s:
        row = s.query(m.HouseholdInvite).filter(m.HouseholdInvite.code_hash.isnot(None)).one()
        assert code not in str(vars(row))
        assert not [e for e in s.query(m.AccountEvent) if code in (e.detail or "")]
    for path in ("/household/join", "/household/join"):       # a mail scanner opens it
        assert w.client.get(path).status_code == 200
    # Opened on the wrong account first: nothing is lost.
    assert not _err(w.post("cam", "claim", code=code))
    r = w.post("sam", "claim", code=code)
    assert not _err(r) and code not in r.headers["location"]
    assert w.invitation("cam") == [] and w.role("sam") is None
    w.post("sam", f"invitations/{w.invitation('sam')[0]}/accept")
    assert w.role("sam") == "member"
    assert _err(w.post("cam", "claim", code=code))
    assert code not in caplog.text


@pytest.mark.parametrize("code", ["", "yhh_wrong", "x" * 5000, "é\x00"])
def test_a_wrong_code_says_the_same_as_a_dead_one(w, code):
    w.create()
    dead = _link(w)
    with SessionLocal() as s:
        row = s.query(m.HouseholdInvite).filter(m.HouseholdInvite.code_hash.isnot(None)).one().id
    w.post("ana", f"invites/{row}/cancel")
    a, b = w.post("ben", "claim", code=dead), w.post("ben", "claim", code=code)
    assert _err(a) and a.headers["location"] == b.headers["location"]


def test_a_link_opens_no_registration(w, monkeypatch):
    monkeypatch.setattr(settings, "auth_registration_open", False)
    w.create()
    code = _link(w)
    assert "/register" not in w.client.get("/household/join").text
    r = w.client.post(f"{PAGE}/claim", data={"code": code})
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
    r = w.client.post("/register", data={"username": "hh-new", "password": "pw-invented",
                                         "email": "hh-new@example.test"})
    assert r.headers["location"] == "/login"
    monkeypatch.setattr(settings, "auth_registration_open", True)
    assert "/register" in w.client.get("/household/join").text


# ------------------------------------------------------------------ one household each
def test_an_account_is_in_one_household(w):
    w.create()
    w.create("cam", "Another family")
    w.join("ben")
    code = _link(w, "cam")
    w.post("cam", "invite", who=w.name("ben"))
    assert _err(w.post("ben", f"invitations/{w.invitation('ben')[0]}/accept"))
    assert _err(w.post("ben", "claim", code=code)) and _err(w.post("ben", "create", name="Mine"))
    assert "Another family" not in w.client.get("/", headers=w.heads["ben"]).text
    w.post("ben", "leave")
    assert not _err(w.post("ben", f"invitations/{w.invitation('ben')[0]}/accept"))
    assert w.member("ben").household_id == w.member("cam").household_id


def _at_once(*calls):
    """Each call in its own thread and session, together. What each raised."""
    gate, out = threading.Barrier(len(calls)), [None] * len(calls)

    def run(i, call):
        with SessionLocal() as s:
            gate.wait()
            try:
                call(s)
            except Exception as ex:
                out[i] = ex
    threads = [threading.Thread(target=run, args=x) for x in enumerate(calls)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    return out


def test_two_yeses_at_once_join_one_household(w):
    w.create()
    w.create("cam", "Another family")
    for by in ("ana", "cam"):
        w.post(by, "invite", who=w.name("ben"))
    first, second = w.invitation("ben")
    ben = SimpleNamespace(id=w.ids["ben"])
    out = _at_once(lambda s: households.accept(s, ben, first),
                   lambda s: households.accept(s, ben, second))
    assert sorted(type(x).__name__ for x in out) == ["NoneType", "Refused"]
    assert w.role("ben") == "member"


def test_the_database_refuses_a_second_household(w, monkeypatch):
    """Even when the check before it saw nothing."""
    w.create()
    w.join("ben")
    monkeypatch.setattr(households, "_member", lambda s, uid: None)
    with SessionLocal() as s, pytest.raises(households.Refused):
        households.create(s, s.get(m.User, w.ids["ben"]), "Second")
    with SessionLocal() as s:
        assert s.query(m.Household).filter_by(name="Second").count() == 0


def test_two_managers_stepping_down_at_once_leave_one(w):
    w.create()
    w.join("ben")
    w.post("ana", f"members/{w.ids['ben']}/manager")
    people = [SimpleNamespace(id=w.ids[n]) for n in ("ana", "ben")]
    out = _at_once(*(lambda s, u=u: households.step_down(s, u) for u in people))
    assert sorted(type(x).__name__ for x in out) == ["NoneType", "Refused"]
    assert sorted([w.role("ana"), w.role("ben")]) == ["manager", "member"]


# ------------------------------------------------------------------ managing and leaving
def test_the_last_manager_stays_until_there_is_another(w):
    w.create()
    w.join("ben", "cam")
    for path in ("leave", "step-down"):
        assert _err(w.post("ana", path)) and w.role("ana") == "manager"
    w.post("ana", f"members/{w.ids['ben']}/manager")
    assert ("household_manager_on", w.ids["ana"]) in w.log("ben")
    with SessionLocal() as s:                                 # one who can't act doesn't count
        s.get(m.User, w.ids["ben"]).is_active = False
        s.commit()
    assert _err(w.post("ana", "leave"))
    with SessionLocal() as s:
        s.get(m.User, w.ids["ben"]).is_active = True
        s.commit()
    assert not _err(w.post("ana", "leave")) and w.role("ana") is None
    assert w.role("ben") == "manager"


def test_a_manager_removes_members_but_not_managers(w):
    w.create()
    w.join("ben", "cam")
    w.post("ana", f"members/{w.ids['ben']}/manager")
    assert _err(w.post("ana", f"members/{w.ids['ben']}/remove")) and w.role("ben") == "manager"
    w.post("ana", "invite", who=w.mail("cam"))
    w.post("ana", f"members/{w.ids['cam']}/remove")
    assert w.role("cam") is None and ("household_removed", w.ids["ana"]) in w.log("cam")
    w.join("cam")                                             # out and in again is clean
    w.post("cam", "leave")
    w.join("cam")


def test_an_older_invitation_doesnt_let_a_removed_member_back_in(w):
    w.create()
    w.post("ana", "invite", who=w.mail("ben"))
    w.join("ben")
    assert w.invitation("ben")
    w.post("ana", f"members/{w.ids['ben']}/remove")
    assert w.invitation("ben") == []
    assert set(_waiting_rows(w)) == {w.name("ben")}           # it still looks unanswered


def test_closing_ends_it_for_everyone(w):
    w.create()
    w.join("ben")
    home = w.member("ana").household_id
    w.post("ana", "close")
    assert w.role("ana") is None and w.role("ben") is None
    assert ("household_closed", w.ids["ana"]) in w.log("ben")
    with SessionLocal() as s:
        assert s.get(m.Household, home) is None


# ------------------------------------------------------------------ who may do what
CHANGES = ("rename", "invite", "link", "close", "step-down", "members/{member}/manager",
           "members/{member}/remove", "invites/{invite}/cancel")


@pytest.mark.parametrize("path", CHANGES)
def test_only_a_manager_changes_it(w, path):
    """A member gets 403; an admin or another household's manager, 404 for ids in it."""
    w.create()
    w.join("ben")
    w.post("ana", "invite", who="made-up")
    w.create("cam", "Another family")
    with SessionLocal() as s:
        invite = s.query(m.HouseholdInvite).filter_by(typed="made-up").one().id
    url = path.format(member=w.ids["ben"], invite=invite)
    data = {"name": "Changed", "who": w.name("sam")}
    assert w.post("ben", url, **data).status_code == 403
    assert w.post("ada", url, **data).status_code == 404
    if "{" in path:
        assert w.post("cam", url, **data).status_code == 404
    assert w.role("ana") == "manager" and w.role("ben") == "member"
    with SessionLocal() as s:
        assert s.get(m.Household, w.member("ana").household_id).name == "Tester family"
        assert s.get(m.HouseholdInvite, invite).cancelled_at is None


def test_someone_elses_invitation_is_a_404(w):
    w.create()
    w.post("ana", "invite", who=w.name("ben"))
    invite = w.invitation("ben")[0]
    for who in ("cam", "ada", "ana"):
        for what in ("accept", "decline"):
            assert w.post(who, f"invitations/{invite}/{what}").status_code == 404
    assert w.invitation("ben") == [invite]


def test_admin_and_manager_give_each_other_nothing(w):
    w.create()
    w.join("ada")
    assert not w.asks(scope.is_household_manager, who="ada")
    assert w.client.get("/users", headers=w.heads["ana"]).status_code == 403
    w.post("ana", "invite", who="someone@example.test")
    assert "someone@example.test" not in w.page("ada")        # a member doesn't see what's typed
    assert "Tester family" not in w.client.get("/users", headers=w.heads["ada"]).text


def test_only_the_web_reaches_it(w):
    with SessionLocal() as s:
        user = s.get(m.User, w.ids["ana"])
        token = oauth.create_pat(s, user, "hh")[1]
        app_token = authn.issue_access_token(user)
    for t in (token, app_token):
        r = w.client.post(f"{PAGE}/create", data={"name": "X"},
                          headers={"Authorization": f"Bearer {t}"})
        assert r.status_code == 403
    assert w.role("ana") is None


def test_closed_on_a_demo_server_and_absent_without_sign_in(w, monkeypatch):
    monkeypatch.setattr(settings, "demo_mode", True)
    assert demo.enabled() and w.post("ana", "create", name="X").status_code == 403
    assert "/settings/household/create" not in w.page("ana") and w.role("ana") is None
    monkeypatch.setattr(settings, "demo_mode", False)
    monkeypatch.setattr(settings, "auth_required", False)
    assert w.client.get(PAGE).status_code == w.client.get("/household/join").status_code == 404


# ------------------------------------------------------------------ what it shows
def test_members_know_each_other_and_nobody_elses_people(w):
    with SessionLocal() as s:
        guest = m.TravelerIdentity(display_name=f"Hh Guest {w.tag}", owner_id=w.ids["ben"])
        trip = m.Trip(name="Hh private", owner_id=w.ids["ben"])
        s.add_all([guest, trip])
        s.flush()
        s.add_all([m.TripTraveler(trip_id=trip.id, traveler_id=t)
                   for t in (guest.id, w.travellers["ben"], w.travellers["cam"])])
        s.commit()
        trip_id = trip.id

    def seen(who):
        return w.asks(scope.visible_traveler_ids, who=who)

    def known(who):
        with SessionLocal() as s:
            user = s.get(m.User, w.ids[who])
            return {u.id for u in s.query(m.User).filter(scope.known_account_filter(s, user))}

    w.create()
    w.post("ana", "invite", who=w.name("ben"))
    before = seen("ana"), known("ana")
    assert w.travellers["ben"] not in before[0]               # asking makes nobody known
    w.join("ben", "sam", "ada")
    assert seen("ana") == before[0] | {w.travellers["ben"]}   # not his guest, not Cam
    assert known("ana") == before[1] | {w.ids[n] for n in ("ben", "sam", "ada")}
    assert w.travellers["ana"] in seen("ada")                 # as for any member
    # It opens no trip, to a manager or an admin.
    for who in ("ana", "sam", "ada"):
        assert w.client.get(f"/trips/{trip_id}", headers=w.heads[who]).status_code == 404
    # A closed account drops out, and sees nothing itself.
    with SessionLocal() as s:
        s.get(m.User, w.ids["ben"]).is_active = False
        s.commit()
    assert seen("ana") == before[0] and w.travellers["ana"] not in seen("ben")
    w.post("ana", f"members/{w.ids['sam']}/remove")
    assert w.ids["sam"] not in known("ana") and w.ids["ana"] not in known("sam")


def test_a_member_can_be_picked_for_a_trip_and_a_share(w):
    w.create()
    w.join("ben", "sam")
    with SessionLocal() as s:
        trip = m.Trip(name="Hh trip", owner_id=w.ids["ana"])
        s.add(trip)
        s.commit()
        ana = s.get(m.User, w.ids["ana"])
        assert {u.id for u in trip_sharing.choices(s, ana, trip)} == {w.ids["ben"], w.ids["sam"]}
        # A guest typed by name is a new guest, whoever in the household has that name.
        from app.trips import who
        typed = who.quick_add_guest(s, trip.id, f"Hh Ben {w.tag}", ana)
        assert typed.id != w.travellers["ben"] and not scope.can_view_trip(
            s, s.get(m.User, w.ids["ben"]), trip)
        s.rollback()
        trip_id = trip.id
    w.client.post(f"/trips/{trip_id}/travelers", headers=w.heads["ana"],
                  data={"traveler_id": w.travellers["ben"]})
    assert w.client.get(f"/trips/{trip_id}", headers=w.heads["ben"]).status_code == 200


def test_who_flew_shows_the_household_to_the_captures_owner_only(w):
    """Named by their shown name, never confirmed by another name of theirs; and
    an admin with support access sees what they would for someone in none."""
    from app.models import TravelItem
    w.create()
    w.join("ben")
    shown, other, guest = f"Hh Ben {w.tag}", f"Zed Alias{w.tag}", f"Nobody Known{w.tag}"

    def at(code, when):
        return {"place": {"raw": code, "iata": code},
                "time": {"local": when, "precision": "datetime", "origin": "document"}}
    with SessionLocal() as s:
        s.get(m.TravelerIdentity, w.travellers["ben"]).aliases = [other]
        s.get(m.User, w.ids["ana"]).share_with_admins = True
        item = TravelItem(
            item_type="flight", schema_version="1.4.0", owner_id=w.ids["ana"],
            source={"type": "gmail", "ref": w.tag, "capture_context": {}},
            extraction={"extractor": "llm", "confidence": 0.9, "payload": {
                "item_type": "flight", "booking_status": "confirmed",
                "travelers": [{"raw_name": n} for n in (shown, other, guest)],
                "flight": {"flight_number": "1", "marketing_carrier": {"name": "T", "iata": "TA"},
                           "departure": at("YYZ", "2031-10-01T08:00"),
                           "arrival": at("GVA", "2031-10-01T20:00")}}},
            resolution={"outcome": "resolved", "targets": []}, review={"required": False},
            status={"extract": "ok", "resolve": "ok"})
        s.add(item)
        s.commit()
        iid = item.id
        tokens = {n: authn.issue_access_token(s.get(m.User, w.ids[n])) for n in ("ana", "ada")}
    ben = str(w.travellers["ben"])

    def seen(who):
        r = w.client.get(f"/api/v1/review/{iid}",
                         headers={"Authorization": f"Bearer {tokens[who]}"})
        assert r.status_code == 200
        d = r.json()
        return (next((p["selected"] for p in d["passengers"] if p["id"] == ben), None),
                d["passenger_names_in_household"], d["passenger_names_unmatched"])

    def page(who):
        r = w.client.get(f"/review/item/{iid}", headers=w.heads[who])
        assert r.status_code == 200
        return r.text
    try:
        assert seen("ana") == (False, [shown], [other, guest])
        assert seen("ada") == (None, [], [shown, other, guest])
        assert "in your\n      household" in page("ana") and f'pax:{ben}"' in page("ana")
        assert "household" not in page("ada") and f'pax:{ben}"' not in page("ada")
        r = w.client.patch(f"/api/v1/review/{iid}", json={"passengers": [ben]},
                           headers={"Authorization": f"Bearer {tokens['ana']}"})
        assert r.status_code == 200, r.text
        assert seen("ana") == (True, [], []) and seen("ada") == (None, [], [shown])
    finally:
        with SessionLocal() as s:
            s.delete(s.get(TravelItem, iid))
            s.commit()


def test_a_trip_counts_a_members_preferences_only_after_their_yes(w):
    """D-289, and what the invitation says about it (§4)."""
    with SessionLocal() as s:
        s.add(m.DiscoveryProfile(traveler_id=w.travellers["ben"],
                                 values={"food": {"allergies": "zz-invented-nut"}}))
        trip = m.Trip(name="Hh pair", owner_id=w.ids["ana"])
        s.add(trip)
        s.commit()
        trip_id = trip.id
        token = authn.issue_access_token(s.get(m.User, w.ids["ana"]))
    w.create()
    w.post("ana", "invite", who=w.name("ben"))
    assert "you are then asked" in w.page("ben")
    w.post("ben", f"invitations/{w.invitation('ben')[0]}/accept")

    def snapshot():
        return w.client.get(f"/api/v1/trips/{trip_id}",
                            headers={"Authorization": f"Bearer {token}"}).text
    try:
        assert "zz-invented-nut" not in snapshot()            # being in it shows nothing
        w.client.post(f"/trips/{trip_id}/travelers", headers=w.heads["ana"],
                      data={"traveler_id": w.travellers["ben"]})
        assert "zz-invented-nut" not in snapshot()
        w.client.post(f"/trips/{trip_id}/my-preferences", headers=w.heads["ben"],
                      data={"include": "yes"})
        assert "zz-invented-nut" in snapshot()
    finally:
        with SessionLocal() as s:
            s.query(m.DiscoveryProfile).filter_by(traveler_id=w.travellers["ben"]).delete()
            s.commit()


def test_a_manager_reaches_nothing_else_of_a_members(w):
    """SPEC-16 §5, each item: asked for by id, and in every list and page of theirs."""
    mark = f"Zz{w.tag}private"
    now = datetime.now(timezone.utc)
    ben = w.ids["ben"]
    with SessionLocal() as s:
        def add(cls, **kw):
            row = cls(**kw)
            s.add(row)
            s.flush()
            return row
        trip = add(m.Trip, name=f"{mark} trip", owner_id=ben)
        plan = add(m.PackingPlan, trip_id=trip.id, user_id=ben, status="done")
        rows = [
            trip, plan,
            add(m.JournalEntry, owner_id=ben, trip_id=trip.id, entry_date="2031-03-04",
                body=f"{mark} diary", source="web"),
            add(m.Document, owner_id=ben, sha256="cd" * 32, content_type="application/pdf",
                size_bytes=9, filename=f"{mark}.pdf", trip_id=trip.id),
            add(m.PackingItem, plan_id=plan.id, trip_id=trip.id, user_id=ben, status="draft",
                category="clothing", item_key="clothing:socks", label=f"{mark} socks"),
            add(m.TripExpense, trip_id=trip.id, owner_id=ben, title=f"{mark} dinner",
                amount="60.00", currency="CAD", payer_id=w.travellers["ben"]),
            add(m.InboxMessage, message_key=f"{mark}-msg", user_id=ben, outcome="captured",
                detail=f"{mark} mail"),
            add(m.DiscoveryProfile, traveler_id=w.travellers["ben"], values={"notes": mark}),
            add(m.PackingProfile, traveler_id=w.travellers["ben"], values={"notes": mark}),
            add(m.TravelItem, item_type="note", schema_version="1.4.0", owner_id=ben,
                source={"type": "gmail", "ref": mark, "received_at": now.isoformat(),
                        "capture_context": {}},
                extraction={"payload": {"item_type": "note", "title": mark}, "confidence": 0.9},
                status={"extract": "ok", "resolve": "pending"})]
        ids = {"trip_id": trip.id, "entry_id": rows[2].id, "doc_id": rows[3].id,
               "packing_item_id": rows[4].id, "expense_id": rows[5].id, "review_id": rows[9].id,
               "traveler_id": w.travellers["ben"], "user_id": ben}
        s.commit()
        keys = [(type(r), r.id if hasattr(r, "id") else r.traveler_id) for r in rows]
        token = authn.issue_access_token(s.get(m.User, w.ids["ana"]))
    w.create()
    w.join("ben")
    client = TestClient(app, follow_redirects=False, raise_server_exceptions=False)
    by_id, lists = set(), 0
    try:
        for path, ops in app.openapi()["paths"].items():
            needs = re.findall(r"{(\w+)}", path)
            fill = {**ids, "item_id": ids["review_id"]}
            if "get" not in ops or not set(needs) <= set(fill):
                continue
            head = ({"Authorization": f"Bearer {token}"} if path.startswith("/api/")
                    else w.heads["ana"])
            r = client.get(path.format(**fill), headers=head)
            assert mark not in r.text, path
            if needs and path not in NOT_PERSONAL:
                assert r.status_code != 200, path
                by_id |= set(needs)
            elif not needs:
                lists += r.status_code == 200
        assert {"trip_id", "entry_id", "doc_id", "expense_id"} <= by_id and lists > 20
        # Nor by the account's own controls.
        for what in ("password", "delete", "admin"):
            assert client.post(f"/users/{ben}/{what}", headers=w.heads["ana"],
                               data={"password": "pw-invented"}).status_code in (403, 404, 405)
    finally:
        with SessionLocal() as s:
            for cls, key in keys:
                s.delete(s.get(cls, key))
            s.commit()


# ------------------------------------------------------------------ deleting an account, and the archive
def _purge(w, who):
    with SessionLocal() as s:
        account_purge.purge(s, w.ids[who])
        s.commit()


def test_the_longest_standing_member_takes_over(w):
    w.create()
    w.join("cam", "ben", "sam")
    home = w.member("ana").household_id
    with SessionLocal() as s:
        now = datetime.now(timezone.utc)
        for i, n in enumerate(("cam", "sam", "ben")):
            s.get(m.HouseholdMember, w.ids[n]).joined_at = now + timedelta(seconds=i)
        s.get(m.HouseholdMember, w.ids["cam"]).managed = True     # never one of these (D-286)
        s.commit()
    w.post("ana", "invite", who="made-up")
    _purge(w, "ana")
    assert (w.role("cam"), w.role("sam"), w.role("ben")) == ("member", "manager", "member")
    assert w.log("sam")[-1] == ("household_manager_on", None)
    with SessionLocal() as s:
        assert s.query(m.HouseholdInvite).filter_by(created_by=w.ids["ana"]).count() == 0
    _purge(w, "ben")                                          # a member just goes
    assert w.role("sam") == "manager"
    _purge(w, "sam")                                          # only the managed one is left
    assert w.role("cam") is None
    with SessionLocal() as s:
        assert s.get(m.Household, home) is None


def _just_before_the_lock(monkeypatch, happens):
    """`happens` in a session of its own, after the caller read its membership
    and before it holds the household."""
    real, todo = households._lock, [happens]

    def lock(session, household_id):
        if todo:
            what = todo.pop()
            with SessionLocal() as other:
                what(other)
        return real(session, household_id)
    monkeypatch.setattr(households, "_lock", lock)


@pytest.mark.parametrize("ends", ["removed", "closed"])
def test_deleting_an_account_whose_membership_just_ended(w, monkeypatch, ends):
    w.create()
    w.join("ben")
    ana = SimpleNamespace(id=w.ids["ana"])
    _just_before_the_lock(monkeypatch, lambda s: (
        households.remove(s, ana, w.ids["ben"]) if ends == "removed" else households.close(s, ana)))
    with SessionLocal() as s:
        households.account_deleted(s, w.ids["ben"])
        s.commit()
    assert w.role("ben") is None and w.role("ana") == ("manager" if ends == "removed" else None)


def test_a_change_never_lands_on_a_household_that_isnt_held(w, monkeypatch):
    """Ana moves to another household while her change waits for the first."""
    w.create()
    _make_managers(w, "cam")
    ana = SimpleNamespace(id=w.ids["ana"])

    def move(s):
        households.leave(s, ana)
        households.create(s, ana, "Second home")
    _just_before_the_lock(monkeypatch, move)
    with SessionLocal() as s, pytest.raises(households.NotFound):
        households.rename(s, ana, "Meant for the first")
    with SessionLocal() as s:
        assert s.get(m.Household, w.member("ana").household_id).name == "Second home"


def test_a_closed_manager_doesnt_stand_in_the_way_of_an_heir(w):
    w.create()
    _make_managers(w, "cam")
    w.join("sam")
    with SessionLocal() as s:
        s.get(m.User, w.ids["cam"]).is_active = False
        s.commit()
    _purge(w, "ana")
    assert (w.role("cam"), w.role("sam")) == ("manager", "manager")
    _purge(w, "sam")                                          # nobody can act: Cam keeps it
    assert w.role("cam") == "manager"


def test_a_members_going_promotes_nobody_while_the_manager_is_closed(w):
    w.create()
    w.join("ben", "sam")
    with SessionLocal() as s:
        s.get(m.User, w.ids["ana"]).is_active = False
        s.commit()
    _purge(w, "ben")
    assert (w.role("ana"), w.role("sam")) == ("manager", "member")


def test_deleting_an_invited_account_isnt_told(w):
    w.create()
    w.post("ana", "invite", who=w.name("ben"))
    before = w.page("ana")
    _purge(w, "ben")
    assert w.page("ana") == before
    with SessionLocal() as s:
        assert s.query(m.HouseholdInvite).filter_by(user_id=w.ids["ben"]).count() == 0


def test_the_archive_holds_the_name_and_role_and_nobody_else(w):
    w.create()
    w.join("ben")
    assert w.asks(archive.account_section, who="ana")["household"] == {
        "name": "Tester family", "role": "manager"}
    w.post("ana", f"members/{w.ids['ben']}/manager")
    section = w.asks(archive.account_section, who="ben")
    assert section["household"]["role"] == "manager"
    by = {e["action"]: e["by"] for e in section["account_log"]}
    assert by["household_manager_on"] == "a household manager"
    assert by["household_joined"] == "you"
    assert w.name("ana") not in str(section) and w.ids["ana"] not in str(section)
    assert w.asks(archive.account_section, who="cam")["household"] is None
