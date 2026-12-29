"""SPEC-17 §3.2 with households (SPEC-16): a manager made with only somebody's
password doesn't keep a manager's powers past that person's second step. And what
else the review page lists: support access, trips nobody owns, what was done in
the household. All data is invented."""
import re
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import event, or_

pytest.importorskip("fastapi")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import (access_review, account_purge, accounts_routes, authn, cli, households, scope,  # noqa: E402
                 second_step, support, trip_links)
from app.auth import RateLimiter  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import SessionLocal, engine  # noqa: E402
from app.models import (AccountEvent, DiscoveryProfile, HomeProfile, Household,  # noqa: E402
                        HouseholdInvite, HouseholdMember, PackingProfile, TravelerIdentity, Trip, TripMember, TripTraveler, User,
                        UserIntegration, UserMfa)
from app.trips import trip_preferences, who  # noqa: E402
from tests.test_second_step import (PW, _access, _all_right, _browser, _confirmed, _enrol,  # noqa: E402
                                    _require, _signed_in, _sso, _user,
                                    mail)  # noqa: F401  (the server's settings, and its clean-up)

PAGE = "/settings/household"


def _clean():
    with SessionLocal() as s:
        ids = [i for (i,) in s.query(User.id).filter(User.username.like("st-%"))]
        homes = [h for (h,) in s.query(Household.id).filter(Household.name.like("St %"))]
        s.query(HouseholdInvite).filter(HouseholdInvite.household_id.in_(homes)).delete()
        s.query(HouseholdMember).filter(HouseholdMember.household_id.in_(homes)).delete()
        # What the tests entered for them, or SQLite's next traveller by that id has it.
        theirs = s.query(TravelerIdentity.id).filter(or_(
            TravelerIdentity.owner_id.in_(ids), TravelerIdentity.display_name == "Mia st"))
        for model in (HomeProfile, PackingProfile, DiscoveryProfile):
            s.query(model).filter(model.traveler_id.in_(theirs)).delete()
        s.query(TravelerIdentity).filter(TravelerIdentity.owner_id.in_(ids)).delete()
        s.query(UserIntegration).filter(UserIntegration.user_id.in_(ids)).delete()
        s.query(Household).filter(Household.id.in_(homes)).delete()
        trips = s.query(Trip.id).filter(Trip.name.like("St ownerless%"))
        s.query(TripTraveler).filter(TripTraveler.trip_id.in_(trips)).delete()
        s.query(Trip).filter(Trip.name.like("St ownerless%")).delete()
        s.commit()


@pytest.fixture(autouse=True)
def home(mail):  # noqa: F811
    """st-ana started a household with a child, Mia; st-eve and st-ben are members."""
    _clean()
    ids = {n: _user(f"st-{n}") for n in ("ana", "eve", "ben")}
    with SessionLocal() as s:
        households.create(s, s.get(User, ids["ana"]), "St family")
        ids["home"] = s.get(HouseholdMember, ids["ana"]).household_id
        ids["mia"] = households.add_person(s, s.get(User, ids["ana"]), "Mia st")
        # Sure, so the tests below are about managers; `_with_a_password` undoes it.
        s.get(TravelerIdentity, ids["mia"]).brought_with = "step"
        for n in ("eve", "ben"):
            s.add(HouseholdMember(user_id=ids[n], household_id=ids["home"], role="member"))
        s.commit()
    households._told = RateLimiter(20, 24 * 3600)
    mail.clear()
    yield ids
    _clean()


def _make(ids, who, *, by="ana", mfa=False):
    r = _signed_in(ids[by], mfa=mfa).post(f"{PAGE}/members/{ids[who]}/manager")
    assert r.headers["location"].endswith("They+are+a+manager+now"), r.headers


def _row(ids, who):
    with SessionLocal() as s:
        m = s.get(HouseholdMember, ids[who])
        return m and (m.role, m.manager_by, m.made_with)


def _acts(ids, who):
    with SessionLocal() as s:
        u, mia = s.get(User, ids[who]), s.get(TravelerIdentity, ids["mia"])
        looks_after = s.query(TravelerIdentity.id).filter(scope.managed_people(s, u)).all()
        answers = {scope.is_household_manager(s, u), scope.can_act_for(s, u, mia.id),
                   (mia.id,) in looks_after}
        assert len(answers) == 1, answers
        return answers.pop()


def _planted(ids, *, who="eve"):
    """A thief with only Ana's password makes Eve a manager; then Ana sets up a step."""
    _make(ids, who)
    assert _acts(ids, who)
    _enrol(ids["ana"])


def test_a_manager_a_password_made_keeps_no_powers(home, mail):
    _planted(home)
    assert _row(home, "eve") == ("manager", home["ana"], "paused") and not _acts(home, "eve")
    eve = _signed_in(home["eve"], mfa=False)
    with SessionLocal() as s:
        asker = _user("st-asker")
        s.get(User, asker).requested_traveler_id = home["mia"]
        s.get(User, asker).requested_household_id = home["home"]
        s.commit()
    for path, data in ((f"members/{home['ben']}/manager", {}), (f"members/{home['ben']}/remove", {}),
                       ("invite", {"who": "st-asker"}), ("link", {}), ("rename", {"name": "Mine"}),
                       ("people", {"name": "Leo"}), ("people/bring", {"traveler_id": home["mia"]}),
                       (f"people/{home['mia']}/rename", {"name": "Xx"}),
                       (f"people/{home['mia']}/remove", {}), (f"people/{home['mia']}/hand-back", {}),
                       (f"people/{home['mia']}/login/{asker}/approve", {}),
                       (f"people/{home['mia']}/login/{asker}/decline", {}), ("close", {}),
                       ("leave", {"copies": home["mia"]})):
        assert eve.post(f"{PAGE}/{path}", data=data).status_code == 403, path
    # Not herself, and not the one who made her.
    for who in ("eve", "ana"):
        for what in ("confirm", "refuse"):
            r = eve.post(f"{PAGE}/members/{home[who]}/{what}")
            assert "msg=" not in r.headers.get("location", ""), (who, what)
    page = eve.get(PAGE).text
    assert "You can't manage the household yet" in page and "Homes</a>" not in page
    assert "st-asker" not in page and "st-asker" not in eve.get("/").text
    for url in ("/review/home", "/trips/settings/travel-profile", "/trips/settings/packing-profile",
                "/trips/settings/discovery-profile"):
        assert "Mia st" not in eve.get(f"{url}?for={home['mia']}").text, url
    api = {"Authorization": f"Bearer {_app_token(home['eve'])}"}
    out = _browser().get("/api/v1/me/household/people", headers=api).json()
    assert out["can_manage"] is False
    assert _browser().post("/api/v1/me/household/people", json={"name": "Leo"},
                           headers=api).status_code == 403
    assert _row(home, "eve")[2] == "paused" and _row(home, "ben")[0] == "member"
    # They may still go, or stop.
    assert "msg=" in eve.post(f"{PAGE}/step-down").headers["location"]
    assert _row(home, "eve") == ("member", None, None)


def _app_token(uid):
    from app import authn
    with SessionLocal() as s:
        return authn.issue_access_token(s.get(User, uid))


def test_their_invitations_and_mail_wait_too(home, mail):
    _make(home, "eve")
    cy = _user("st-cy")
    _signed_in(home["eve"], mfa=False).post(f"{PAGE}/invite", data={"who": "st-cy"})
    with SessionLocal() as s:
        assert households.incoming(s, s.get(User, cy))
    _enrol(home["ana"])
    with SessionLocal() as s:
        assert not households.incoming(s, s.get(User, cy))
        kid = s.get(User, _user("st-kid"))
        assert households.ask_managers(s, kid, "Mia st", "st-eve") == []


def test_all_right_gives_the_powers_back(home):
    _planted(home)
    page, seen = _access(ana := _signed_in(home["ana"], mfa=True))
    assert "can do nothing there until you" in page and "Make a member" in page
    assert "This is all right" in page
    assert "/account/access" in ana.get("/").text
    # A session with only the password can't answer, nor someone else.
    thief = _signed_in(home["ben"], mfa=False)
    assert thief.post(f"{PAGE}/members/{home['eve']}/confirm").status_code == 303
    assert not _acts(home, "eve")
    assert _all_right(ana).status_code == 303
    assert _row(home, "eve")[2] == "step" and _acts(home, "eve")
    with SessionLocal() as s:
        assert not access_review.due(s, s.get(User, home["ana"]))
    assert "can invite and remove people" in _access(ana)[0]


def test_the_household_page_answers_as_well(home):
    _planted(home)
    ana = _signed_in(home["ana"], mfa=True)
    assert "waiting to be confirmed" in ana.get(PAGE).text
    assert "msg=" in ana.post(f"{PAGE}/members/{home['eve']}/confirm").headers["location"]
    assert _acts(home, "eve")
    # Once confirmed, no manager takes that back (D-288).
    assert ana.post(f"{PAGE}/members/{home['eve']}/refuse").status_code == 404
    assert _acts(home, "eve")
    assert ana.post(f"{PAGE}/members/{home['ben']}/confirm").status_code == 404
    assert ana.post(f"{PAGE}/members/nobody/refuse").status_code == 404


def test_a_planted_manager_cannot_make_a_sure_one(home):
    """Eve sets up a step of her own and makes Ben a manager with it: he is still
    there by Ana's password alone."""
    _make(home, "eve")
    _enrol(home["eve"])
    _make(home, "ben", by="eve", mfa=True)
    assert _row(home, "ben") == ("manager", home["eve"], None)      # not surer than Eve
    # Before Ana's step she can't confirm him either; nor can he confirm her.
    eve = _signed_in(home["eve"], mfa=True)
    eve.post(f"{PAGE}/members/{home['ben']}/confirm")
    assert _row(home, "ben")[2] is None
    _enrol(home["ana"])
    assert not _acts(home, "eve") and not _acts(home, "ben")
    for one, other in (("eve", "ben"), ("ben", "eve")):
        _signed_in(home[one], mfa=True).post(f"{PAGE}/members/{home[other]}/confirm")
        _all_right(_signed_in(home[one], mfa=True))
    assert not _acts(home, "eve") and not _acts(home, "ben")


def test_one_made_with_a_proven_step_acts_at_once(home):
    _enrol(home["ana"])
    _make(home, "eve", mfa=True)
    assert _row(home, "eve")[2] == "step" and _acts(home, "eve")
    _require()
    assert _acts(home, "eve")


def test_another_sure_manager_can_confirm(home):
    _make(home, "ben")
    _planted(home)
    ana = _signed_in(home["ana"], mfa=True)
    ana.post(f"{PAGE}/members/{home['ben']}/confirm")
    _enrol(home["ben"])
    ben = _signed_in(home["ben"], mfa=True)
    r = _signed_in(home["ben"], mfa=False).post(f"{PAGE}/members/{home['eve']}/confirm")
    assert r.headers["location"].startswith("/login")
    assert not _acts(home, "eve")
    assert "msg=" in ben.post(f"{PAGE}/members/{home['eve']}/confirm").headers["location"]
    assert _acts(home, "eve")


def test_requiring_one_pauses_until_it_is_said_and_lifting_it_ends_that(home):
    _make(home, "eve")
    _require()
    assert _acts(home, "ana") and not _acts(home, "eve")
    with SessionLocal() as s:
        second_step._put(s, second_step._REQUIRED, "0")
        s.commit()
    assert _acts(home, "eve")


def test_removing_the_step_later_brings_nobody_back(home):
    _planted(home)
    with SessionLocal() as s:
        s.query(UserMfa).filter_by(user_id=home["ana"]).delete()
        s.commit()
    assert not _acts(home, "eve")


@pytest.mark.parametrize("gone", ["step-down", "leave"])
def test_saying_no_from_outside_gains_nothing(home, gone):
    """The thief made Eve a manager, then used Ana's password to step her down."""
    _make(home, "eve")
    assert "msg=" in _signed_in(home["ana"], mfa=False).post(f"{PAGE}/{gone}").headers["location"]
    _enrol(home["ana"])
    ana = _signed_in(home["ana"], mfa=True)
    assert "St family" in _access(ana)[0] and "can do nothing there" in _access(ana)[0]
    r = ana.post("/account/access", data={"remove": f"manager:{home['eve']}"})
    assert r.status_code == 200 and "Removed." in r.text
    assert _row(home, "eve") == ("member", None, None)
    assert _row(home, "ana") == (("member", None, None) if gone == "step-down" else None)
    # Nobody manages it: the page says so, the people stay, and there is one way out.
    ben = _signed_in(home["ben"], mfa=False)
    page = ben.get(PAGE).text
    assert "Nobody can manage this household now" in page and "Mia st" in page
    assert "household-manager" in page
    assert not any(_acts(home, n) for n in ("ana", "eve", "ben"))
    assert cli.main(["household-manager", "st-ben"]) == 0
    assert _acts(home, "ben") and "Nobody can manage" not in ben.get(PAGE).text


def test_a_password_alone_answers_nothing(home):
    _make(home, "eve")
    thief = _signed_in(home["ana"], mfa=False)
    r = thief.post("/account/access", data={"remove": f"manager:{home['eve']}"})
    assert r.status_code == 403
    for what in ("confirm", "refuse"):
        assert "err=" in thief.post(f"{PAGE}/members/{home['eve']}/{what}").headers["location"]
    assert _row(home, "eve") == ("manager", home["ana"], None)


def test_the_operator_can_name_someone_from_outside(home):
    _planted(home)
    assert cli.main(["household-manager", "st-nobody"]) == 1
    out = _user("st-out")
    assert cli.main(["household-manager", "st-out"]) == 1
    assert cli.main(["household-manager", "st-out", "--with", "st-ben"]) == 0
    with SessionLocal() as s:
        assert s.get(HouseholdMember, out).role == "manager"


def _delete(uid):
    with SessionLocal() as s:
        account_purge.purge(s, uid)
        s.commit()


@pytest.mark.parametrize("required", [False, True])
def test_an_heir_is_no_surer_than_the_one_they_follow(home, required):
    """The thief makes Eve a manager and leaves as Ana; Eve deletes her account."""
    _make(home, "eve")
    _signed_in(home["ana"], mfa=False).post(f"{PAGE}/leave")
    _delete(home["eve"])
    assert _row(home, "ben") == ("manager", home["ana"], None)
    if required:
        _require()
        assert not _acts(home, "ben")
    _enrol(home["ana"])
    assert _row(home, "ben")[2] == "paused" and not _acts(home, "ben")


def test_a_founders_heir_takes_over_beside_one_who_waits(home):
    _planted(home)
    _delete(home["ana"])
    assert not _acts(home, "eve") and _acts(home, "ben")


def test_one_made_further_down_waits_too_and_keeps_waiting(home):
    """Ana's password made Ben, Ben's made Eve; Ben goes before Ana notices."""
    _make(home, "ben")
    _make(home, "eve", by="ben")
    _signed_in(home["ben"], mfa=False).post(f"{PAGE}/step-down")
    assert _row(home, "eve") == ("manager", home["ana"], None)
    _make(home, "ben", by="eve")
    _enrol(home["ana"])
    assert _row(home, "eve")[2] == _row(home, "ben")[2] == "paused"


def test_your_own_step_pauses_those_you_made_not_yourself(home):
    _make(home, "ben")
    _make(home, "eve", by="ben")
    _enrol(home["ben"])
    assert _acts(home, "ben") and not _acts(home, "eve")
    ben = _signed_in(home["ben"], mfa=True)
    assert "can do nothing there until you" in _access(ben)[0]


def _long_ago(ids, *who):
    then = second_step._now() - timedelta(days=40)
    with SessionLocal() as s:
        for n in who:
            s.get(HouseholdMember, ids[n]).manager_at = then
        s.query(TravelerIdentity).filter_by(id=ids["mia"]).update({"brought_at": then})
        s.commit()


@pytest.mark.parametrize("required", [False, True])
def test_an_ex_partner_who_left_long_ago_has_no_say(home, required):
    _make(home, "ben")
    _signed_in(home["ana"], mfa=False).post(f"{PAGE}/leave")
    _long_ago(home, "ben")
    if required:
        _require()
    _enrol(home["ana"])
    ana = _signed_in(home["ana"], mfa=True)
    assert _acts(home, "ben")
    assert "st-ben" not in _access(ana)[0]
    for what in ("confirm", "refuse"):
        assert ana.post(f"{PAGE}/members/{home['ben']}/{what}").status_code == 404
    ana.post("/account/access", data={"remove": f"manager:{home['ben']}"})
    assert _acts(home, "ben") and not _acts(home, "ana")


def test_a_recent_ex_can_say_no_and_gets_nothing(home):
    _make(home, "ben")
    a = _signed_in(home["ana"], mfa=False)
    a.post(f"{PAGE}/leave")
    a.post(f"{PAGE}/create", data={"name": "St new"})
    _enrol(home["ana"])
    ana = _signed_in(home["ana"], mfa=True)
    assert "msg=" in ana.post(f"{PAGE}/members/{home['ben']}/refuse").headers["location"]
    assert _row(home, "ben")[0] == "member"
    with SessionLocal() as s:
        assert not scope.can_act_for(s, s.get(User, home["ana"]), home["mia"])


# ------------------------------------------------------------------ people and logins
def _trip(owner, *travellers):
    with SessionLocal() as s:
        t = Trip(name="St ownerless not", owner_id=owner)
        s.add(t)
        s.flush()
        for tid in travellers:
            s.add(TripTraveler(trip_id=t.id, traveler_id=tid))
        s.commit()
        return t.id


def _join(ids, who, founder):
    """`who` leaves, and joins the household of `founder` by invitation."""
    c = _signed_in(ids[who], mfa=False)
    c.post(f"{PAGE}/close")
    founder.post(f"{PAGE}/invite", data={"who": f"st-{who}"})
    code = re.search(r"/invitations/([\w-]+)/accept", c.get(PAGE).text).group(1)
    c.post(f"{PAGE}/invitations/{code}/accept")
    return c


def _approve(ids, by, manager):
    """A new account asks to be Mia, and `manager` says yes."""
    kid = _user("st-kid")
    with SessionLocal() as s:
        s.get(User, kid).requested_traveler_id = ids["mia"]
        s.get(User, kid).requested_household_id = s.get(HouseholdMember, ids[manager]).household_id
        s.commit()
    return kid, by.post(f"{PAGE}/people/{ids['mia']}/login/{kid}/approve")


def _reads(uid, trip):
    return _signed_in(uid, mfa=False).get(f"/trips/{trip}").status_code == 200


@pytest.mark.parametrize("required", [False, True])
def test_a_thiefs_own_household_gets_nobody(home, required):
    """Pat founds a household and has "Ana", by password, bring Mia into it."""
    trip = _trip(home["ana"], home["mia"])
    home["pat"] = _user("st-pat")
    _enrol(home["pat"])
    pat = _signed_in(home["pat"], mfa=True)
    pat.post(f"{PAGE}/create", data={"name": "St thief"})
    as_ana = _join(home, "ana", pat)
    pat.post(f"{PAGE}/members/{home['ana']}/manager")
    assert "msg=" in as_ana.post(f"{PAGE}/people/bring",
                                 data={"traveler_id": home["mia"]}).headers["location"]
    as_ana.post(f"{PAGE}/step-down")
    assert "Mia st" in pat.get(f"/review/home?for={home['mia']}").text
    if required:
        _require()
        assert "Mia st" not in pat.get(f"/review/home?for={home['mia']}").text
    _enrol(home["ana"])
    ana = _signed_in(home["ana"], mfa=True)
    assert "Mia st" not in pat.get(f"/review/home?for={home['mia']}").text
    assert "Closed until" in pat.get(PAGE).text
    for path in ("rename", "remove", "hand-back"):
        assert pat.post(f"{PAGE}/people/{home['mia']}/{path}", data={"name": "X"}).status_code == 404
    assert _approve(home, pat, "pat")[1].status_code == 404
    # She is only a member there by now, and is asked all the same.
    assert "brought into the household “St thief” by you" in _access(ana)[0]
    assert "/account/access" in ana.get("/").text
    # Not with a password, and by nobody else.
    key = {"remove": f"person:{home['mia']}"}
    assert _signed_in(home["ana"], mfa=False).post("/account/access", data=key).status_code in (303, 403)
    assert "already gone" in pat.post("/account/access", data=key).text
    assert "Removed." in ana.post("/account/access", data=key).text
    with SessionLocal() as s:
        mia = s.get(TravelerIdentity, home["mia"])
        assert (mia.household_id, mia.owner_id, mia.brought_by) == (None, home["ana"], None)
        assert s.get(Trip, trip) is not None


def test_a_login_opens_the_trips_of_whoever_approved_it_only(home):
    """Had Pat's household kept Mia, approving her login still opens nothing of Ana's."""
    trip = _trip(home["ana"], home["mia"])
    _make(home, "eve")
    kid, r = _approve(home, _signed_in(home["eve"], mfa=False), "eve")
    assert "msg=Linked" in r.headers["location"] and not _reads(kid, trip)


def _approved_as_ana(ids):
    trip = _trip(ids["ana"], ids["mia"])
    kid, r = _approve(ids, _signed_in(ids["ana"], mfa=False), "ana")
    assert "msg=Linked" in r.headers["location"] and _reads(kid, trip)
    return kid, trip


@pytest.mark.parametrize("how", ["own step", "required"])
def test_a_login_approved_with_her_password_waits_on_her_trips_too(home, how):
    kid, trip = _approved_as_ana(home)
    if how == "required":
        boss = _user("st-boss", admin=True)
        _enrol(boss)
        with SessionLocal() as s:
            second_step._put(s, second_step._REQUIRED, "1")
            second_step._households_too(s)
            s.commit()
    _enrol(home["ana"])
    later = _trip(home["ana"])
    with SessionLocal() as s:
        who.add_to_roster(s, later, s.get(TravelerIdentity, home["mia"]))
        s.commit()
        rows = {r.trip_id: r.awaiting_owner for r in s.query(TripTraveler).filter_by(
            traveler_id=home["mia"])}
    assert rows == {trip: True, later: True}
    ana = _signed_in(home["ana"], mfa=True)
    page = _access(ana)[0]
    assert "got a login as Mia st, approved by you" in page and page.count("st-kid") == 2
    assert _all_right(ana).status_code == 303
    with SessionLocal() as s:
        assert not s.query(TripTraveler).filter_by(
            traveler_id=home["mia"], awaiting_owner=True).count()


def test_saying_no_to_a_login_keeps_it_off_her_trips(home):
    kid, trip = _approved_as_ana(home)
    _enrol(home["ana"])
    ana = _signed_in(home["ana"], mfa=True)
    assert "Removed." in ana.post("/account/access",
                                  data={"remove": f"login:{home['mia']}"}).text
    _all_right(ana)
    with SessionLocal() as s:
        assert s.get(TripTraveler, (trip, home["mia"])).awaiting_owner
        assert not access_review.due(s, s.get(User, home["ana"]))


def test_the_next_login_is_not_the_one_she_approved(home):
    """An admin unlinks the account Ana approved and links another to the traveller."""
    kid, _ = _approved_as_ana(home)
    other = _user("st-other")
    with SessionLocal() as s:
        authn.link_traveller(s, s.get(User, kid), None)
        s.commit()
        authn.link_traveller(s, s.get(User, other), home["mia"])
        s.commit()
    _enrol(home["ana"])
    with SessionLocal() as s:
        assert s.get(TravelerIdentity, home["mia"]).brought_by is None
    assert 'value="login:' not in _access(_signed_in(home["ana"], mfa=True))[0]


def test_what_an_unlinked_account_entered_stays_hidden_when_they_are_brought_in(home):
    """D-294 and SPEC-17 §3.2 together: who may open them, then whose words they are."""
    with SessionLocal() as s:
        mia = s.get(TravelerIdentity, home["mia"])
        mia.nationality, mia.details_user_id = "CA", _user("st-gone")
        s.commit()
    _make(home, "eve")
    with SessionLocal() as s:
        s.get(HouseholdMember, home["eve"]).made_with = "step"
        s.commit()
    page = f"/trips/settings/travel-profile?for={home['mia']}"
    eve = _signed_in(home["eve"], mfa=False)
    assert "Another account kept the travel details" in eve.get(page).text
    _with_a_password(home)
    with SessionLocal() as s:
        s.get(TravelerIdentity, home["mia"]).brought_with = "paused"
        s.commit()
    assert "Another account kept" not in eve.get(page).text
    ana = _signed_in(home["ana"], mfa=False).get(page).text
    assert "Another account kept the travel details" in ana


def _with_a_password(ids):
    with SessionLocal() as s:
        s.query(TravelerIdentity).filter_by(id=ids["mia"]).update({"brought_with": None})
        s.commit()


def test_a_person_waits_with_the_requirement_and_not_without(home):
    _make(home, "eve")
    with SessionLocal() as s:
        s.get(HouseholdMember, home["eve"]).made_with = "step"
        s.commit()
    _with_a_password(home)

    def opens(who_):
        with SessionLocal() as s:
            return scope.can_act_for(s, s.get(User, home[who_]), home["mia"])
    assert opens("ana") and opens("eve")
    _require()
    assert opens("ana") and not opens("eve") and not opens("ben")
    with SessionLocal() as s:
        second_step._put(s, second_step._REQUIRED, "0")
        s.commit()
    assert opens("eve")
    _long_ago(home)
    _require()
    assert opens("eve")                              # mailed at the time, and long ago


def test_all_right_opens_a_person_to_the_other_managers(home):
    _with_a_password(home)
    _enrol(home["ana"])
    _make(home, "eve", mfa=True)
    with SessionLocal() as s:
        assert not scope.can_act_for(s, s.get(User, home["eve"]), home["mia"])
    assert "Closed until" in _signed_in(home["eve"], mfa=False).get(PAGE).text
    _all_right(_signed_in(home["ana"], mfa=True))
    assert _acts(home, "eve")


def test_the_managers_are_mailed(home, mail):
    _make(home, "eve")
    assert {to for to, _, _ in mail} == {"st-ana@example.test"}      # not who it is about
    assert "st-eve" not in mail[0][2] and "St family" not in mail[0][2]
    mail.clear()
    kid = _user("st-kid")
    with SessionLocal() as s:
        user = s.get(User, kid)
        user.requested_traveler_id, user.requested_household_id = home["mia"], home["home"]
        s.commit()
    r = _signed_in(home["eve"], mfa=False).post(f"{PAGE}/people/{home['mia']}/login/{kid}/approve")
    assert "msg=Linked" in r.headers["location"]
    assert "owned by whoever approved it" in mail[-1][2]
    told = [(to, body) for to, subject, body in mail if "household changed" in subject]
    assert {to for to, _ in told} == {"st-ana@example.test", "st-eve@example.test"}
    assert not any("st-kid" in b or "Mia" in b for _, b in told)
    # Ana sees who did it, on the page.
    _enrol(home["ana"])
    page = _access(_signed_in(home["ana"], mfa=True))[0]
    assert "approved by st-eve" in page and "st-kid" in page
    assert "added to the household by you" not in page               # Mia has her own login now


def test_those_mails_are_few_and_not_to_a_doubted_address(home, mail):
    with SessionLocal() as s:
        for _ in range(30):
            households._tell_managers(s, home["home"], "x", by=home["ana"])
        assert len(mail) == 20
        households._told = RateLimiter(20, 24 * 3600)
        s.get(User, home["ana"]).email_unproven_at = second_step._now()
        s.commit()
        mail.clear()
        households._tell_managers(s, home["home"], "x", by=home["ana"])
    assert mail == []


def test_whoever_did_it_is_mailed_each_time(home, mail):
    """A thief's doings in somebody's name reach that somebody."""
    _make(home, "eve")
    _make(home, "ben")
    ben = _signed_in(home["ben"], mfa=False)
    out = _signed_in(_user("st-out"), mfa=False)

    def told(client, path, to, **data):
        mail.clear()
        assert "msg=" in client.post(f"{PAGE}/{path}", data=data).headers["location"], path
        return [(t, b) for t, subject, b in mail if "household changed" in subject and t == to]
    b, o = "st-ben@example.test", "st-out@example.test"
    seen = [told(ben, "people", b, name="Leo st")]
    with SessionLocal() as s:
        leo = s.query(TravelerIdentity).filter_by(display_name="Leo st").one().id
    seen += [told(ben, f"people/{leo}/hand-back", b),
             told(ben, "people/bring", b, traveler_id=leo), told(ben, "step-down", b),
             told(ben, "leave", b)]
    told(_signed_in(home["ana"], mfa=False), "invite", o, who="st-out")
    code = re.search(r"/invitations/([\w-]+)/accept", out.get(PAGE).text).group(1)
    seen.append(told(out, f"invitations/{code}/accept", o))
    out.post(f"{PAGE}/leave")
    out.post(f"{PAGE}/create", data={"name": "St own"})
    seen.append(told(out, "close", o))
    assert [len(x) for x in seen] == [1] * 7
    assert not any(n in x[0][1] for x in seen for n in ("Leo", "St family", "st-ana"))


def test_the_page_lists_invitations_and_people_and_takes_one_back(home):
    _signed_in(home["ana"], mfa=False).post(f"{PAGE}/invite", data={"who": "someone@example.test"})
    _enrol(home["ana"])
    ana = _signed_in(home["ana"], mfa=True)
    page, _ = _access(ana)
    assert "someone@example.test" in page and "added to the household by you" in page
    key = re.search(r'value="(invite:[^"]+)"', page).group(1)
    assert 'value="done:' not in page
    # A member sees none of it, and can't use its key.
    ben = _signed_in(home["ben"], mfa=False)
    assert "someone@example.test" not in _access(ben)[0]
    assert "already gone" in ben.post("/account/access", data={"remove": key}).text
    ana.post("/account/access", data={"remove": key})
    assert "someone@example.test" not in _access(ana)[0]


def test_support_access_is_listed_and_ended_there(home):
    with SessionLocal() as s:
        support.grant(s, s.get(User, home["ben"]), "7d")
    _enrol(home["ben"])
    ben = _signed_in(home["ben"], mfa=True)
    page, _ = _access(ben)
    assert "can look at your trips and Inbox, until" in page
    ben.post("/account/access", data={"remove": "support:on"})
    with SessionLocal() as s:
        assert not scope.support_live(s.get(User, home["ben"]))
    assert "can look at your trips" not in _access(ben)[0]


def test_a_connection_is_listed_with_where_it_goes(home):
    """Someone with the password could have pointed it at a server of their own."""
    with SessionLocal() as s:
        s.add(UserIntegration(user_id=home["ben"], kind="airtrail", credential_ct="x",
                              base_url="https://flights.evil.example"))
        s.commit()
    ben = _signed_in(home["ben"], mfa=False)
    assert "https://flights.evil.example: gets what you commit" in _access(ben)[0]
    ana = _signed_in(home["ana"], mfa=False)
    assert "evil.example" not in _access(ana)[0]
    assert "already gone" in ana.post("/account/access",
                                      data={"remove": "connection:airtrail"}).text
    assert "Removed." in ben.post("/account/access", data={"remove": "connection:airtrail"}).text
    with SessionLocal() as s:
        assert s.query(UserIntegration).filter_by(user_id=home["ben"]).count() == 0


def test_an_admin_sees_the_shares_of_trips_nobody_owns(home):
    boss = _user("st-boss", admin=True)
    with SessionLocal() as s:
        trip = Trip(name="St ownerless trip", owner_id=None)
        s.add(trip)
        s.flush()
        s.add(TripMember(trip_id=trip.id, user_id=home["eve"]))
        s.commit()
        tid = trip.id
    page, _ = _access(c := _signed_in(boss, mfa=False))
    assert "can view “St ownerless trip”" in page
    key = re.search(r'value="(share:[^"]+)"', page).group(1)
    ana = _signed_in(home["ana"], mfa=False)
    assert "St ownerless" not in _access(ana)[0]
    assert "already gone" in ana.post("/account/access", data={"remove": key}).text
    assert "Removed." in c.post("/account/access", data={"remove": key}).text
    with SessionLocal() as s:
        assert s.query(TripMember).filter_by(trip_id=tid).count() == 0


@pytest.mark.parametrize("required", [False, True])
def test_a_named_manager_hears_of_a_sign_up_either_way(home, monkeypatch, mail, required):
    monkeypatch.setattr(settings, "auth_registration_open", True)
    monkeypatch.setattr(accounts_routes, "_ask_limiter", RateLimiter(100, 60))
    monkeypatch.setattr(accounts_routes, "send_email",
                        lambda to, subject, body: mail.append((to, subject, body)))
    if required:
        _require()
    answers = []
    for n, manager in (("one", "st-ana"), ("two", "st-nobody")):
        mail.clear()
        r = _browser().post("/register", data={
            "username": f"st-{n}", "password": PW, "email": f"{n}@example.test",
            "new_traveler": "Mia st", "household_manager": manager})
        answers.append((r.status_code, r.headers.get("location")))
        asked = [to for to, subject, _ in mail if "someone in your household" in subject]
        assert asked == (["st-ana@example.test"] if manager == "st-ana" else [])
    assert answers[0] == answers[1]


def test_someone_whose_provider_vouches_is_offered_the_page_once(monkeypatch, home):
    uid = _user("st-sue", auth_source="oidc", external_subject="oidc:st-sue-sub",
                password_hash=None)
    with SessionLocal() as s:
        support.grant(s, s.get(User, uid))
    # Without the provider's word it isn't asked.
    _, r = _sso(monkeypatch, "st-sue", amr=["pwd"])
    assert r.headers["location"] == "/account"
    c, r = _sso(monkeypatch, "st-sue", amr=["mfa"])
    assert r.headers["location"] == "/account/access?next=%2Faccount"
    assert "This is all right" in _access(c)[0]
    again, r = _sso(monkeypatch, "st-sue", amr=["mfa"])
    assert r.headers["location"] == "/account"
    with SessionLocal() as s:
        assert access_review.due(s, s.get(User, uid))
    assert _all_right(again).status_code == 303
    with SessionLocal() as s:
        assert not access_review.due(s, s.get(User, uid), passed=True)


def test_nothing_to_look_at_offers_nothing(monkeypatch, home):
    _user("st-sue", auth_source="oidc", external_subject="oidc:st-sue-sub", password_hash=None)
    _, r = _sso(monkeypatch, "st-sue", amr=["mfa"])
    assert r.headers["location"] == "/account"


def test_behind_a_proxy_that_asks_for_one_home_has_the_line(monkeypatch, home):
    uid = _user("st-sue", auth_source="proxy", external_subject="proxy:st-sue",
                password_hash=None)
    with SessionLocal() as s:
        support.grant(s, s.get(User, uid))
    monkeypatch.setattr(settings, "auth_proxy_header_trust", True)
    c = _browser()
    c.headers[settings.auth_proxy_header] = "st-sue"
    assert "/account/access" not in c.get("/").text             # nobody says it asks for one
    monkeypatch.setattr(settings, "auth_proxy_mfa_trusted", True)
    assert "/account/access" in c.get("/").text
    assert _all_right(c).status_code == 303
    assert "/account/access" not in c.get("/").text


# ------------------------------------------------------------------ what is read elsewhere, and who is left
def _closed_mia(ids, required=False):
    """Pat's household has Mia, whom "Ana" brought with a password before she left. Now
    Ana has a step. Everything is entered for Mia."""
    with SessionLocal() as s:
        mia = s.get(TravelerIdentity, ids["mia"])
        mia.nationality, mia.notes, mia.aliases = "NZ", "zqx-notes", ["zqx-alias"]
        s.add(DiscoveryProfile(traveler_id=mia.id, values={
            "food": {"allergies": "zqx-nuts", "dietary_restrictions": ["vegan"]},
            "practical": {"mobility": "wheelchair"}}))
        s.add(PackingProfile(traveler_id=mia.id, values={"questionnaire": {"style": "zqx-pack"}}))
        s.add(HomeProfile(traveler_id=mia.id, kind="residence", label="zqx-home", lat=1.0,
                          lon=1.0, radius_km=5))
        s.commit()
    ids["pat"] = _user("st-pat")
    _enrol(ids["pat"])
    pat = _signed_in(ids["pat"], mfa=True)
    pat.post(f"{PAGE}/create", data={"name": "St thief"})
    as_ana = _join(ids, "ana", pat)
    pat.post(f"{PAGE}/members/{ids['ana']}/manager")
    as_ana.post(f"{PAGE}/people/bring", data={"traveler_id": ids["mia"]})
    as_ana.post(f"{PAGE}/leave")
    if required:
        _require()
    _enrol(ids["ana"])
    return pat


def _everything_read(uid, trip, mia):
    """Every way to what is entered for someone else: the trip (page, PDF, API, which MCP's
    get_trip returns as it is, the combined preferences, a Discover run, the roster, what a
    linked server is sent), their own pages and API for a manager, and the export. A name on a
    ticket is still matched with their other names, which shows those to nobody."""
    from app import archive, archive_import, link_payload
    from app.models import TripLink
    from app.trips import pdf
    from app.trips import trip_preferences
    from app.trips.routes import _travelers_context
    client = _signed_in(uid, mfa=True)
    with SessionLocal() as s:
        user, row = s.get(User, uid), s.get(Trip, trip)
        token = {"Authorization": f"Bearer {authn.issue_access_token(user, mfa=True)}"}
        out = {
            "trip page": client.get(f"/trips/{trip}").text,
            "pdf": pdf.render_timeline_html(s, row, user=user),
            "combined": trip_preferences.combined_values(s, trip),
            "discover": trip_preferences.discover_profile(s, row, user, None),
            "roster": [t for t in _travelers_context(s, trip, user)["travelers"]
                       if t["id"] == mia],
            "export": archive.people_section(s, user),
            # Whom an import may fill in, or offer as "the same person".
            "import": [vars(who.details(p, None)) for p in archive_import._people_of(s, user)
                       if p.id == mia],
            "linked": link_payload.document(
                s, TripLink(id="0" * 36, trip_id=trip, role="traveller", details=True), row,
                server_id="0" * 36)}
    out["api trip"] = _browser().get(f"/api/v1/trips/{trip}", headers=token).text
    for path in ("discovery-profile", "packing-profile"):
        out[f"api {path}"] = _browser().get(f"/api/v1/me/{path}?for={mia}", headers=token).text
    for path in ("/review/home", "/trips/settings/travel-profile",
                 "/trips/settings/packing-profile", "/trips/settings/discovery-profile"):
        out[path] = client.get(f"{path}?for={mia}").text
    return {k: str(v) for k, v in out.items()}


def _told(read):
    return {k for k, v in read.items() if "zqx-" in v or "'NZ'" in v or ">NZ<" in v}


@pytest.mark.parametrize("required", [False, True])
def test_nothing_entered_for_someone_in_doubt_is_read_anywhere(home, required):
    pat = _closed_mia(home, required)
    trip = _trip(home["pat"])
    assert pat.post(f"/trips/{trip}/travelers", data={"traveler_id": home["mia"]}).status_code < 400
    read = _everything_read(home["pat"], trip, home["mia"])
    assert "Mia st" in read["roster"] and _told(read) == set()
    # Ana's own trips go on as they were, and once she says it was her, so does Pat's.
    hers = _trip(home["ana"], home["mia"])
    with SessionLocal() as s:
        assert trip_preferences.combined_values(s, hers)["food"]["allergies"] == ["zqx-nuts"]
    _all_right(_signed_in(home["ana"], mfa=True))
    assert _told(_everything_read(home["pat"], trip, home["mia"])) == {
        "trip page", "combined", "discover", "roster", "export", "import", "api trip",
        "api discovery-profile", "api packing-profile", "/review/home",
        "/trips/settings/travel-profile", "/trips/settings/discovery-profile"}


def _alone_with_ben(ids):
    """Ana makes Ben a manager and leaves, and so does Eve; then a step is required."""
    _make(ids, "ben")
    for n in ("eve", "ana"):
        assert "msg=" in _signed_in(ids[n], mfa=False).post(f"{PAGE}/leave").headers["location"]
    _require()
    assert not _acts(ids, "ben")


def _mia(ids):
    with SessionLocal() as s:
        t = s.get(TravelerIdentity, ids["mia"])
        return t and (t.household_id, t.owner_id)


def test_the_last_one_cannot_leave_a_child_with_nobody(home, capsys):
    _alone_with_ben(home)
    _enrol(home["ben"])
    ben = _signed_in(home["ben"], mfa=True)
    r = ben.post(f"{PAGE}/leave").headers["location"]
    assert "err=" in r and "Mia+st" in r and "household-manager" in r
    ben.post(f"{PAGE}/step-down")                       # nor by going round
    assert "err=" in ben.post(f"{PAGE}/leave").headers["location"]
    assert _mia(home)[0] == home["home"] and _row(home, "ben")[0] == "member"
    # What it says to do works: he manages it, and closing it gives him Mia.
    assert cli.main(["household-manager", "st-ben"]) == 0
    assert "msg=" in ben.post(f"{PAGE}/close").headers["location"]
    assert _mia(home) == (None, home["ben"])


def test_closing_cannot_leave_one_with_nobody_either(home, capsys):
    """Ana brought Mia in with a password, made Ben a manager with a step, and is gone."""
    _make(home, "ben", mfa=True)
    with SessionLocal() as s:
        s.get(HouseholdMember, home["ben"]).made_with = "step"
        s.get(TravelerIdentity, home["mia"]).brought_with = "paused"
        s.commit()
    _delete(home["ana"])
    ben = _signed_in(home["ben"], mfa=False)
    assert "household-manager" in ben.post(f"{PAGE}/close").headers["location"]
    assert _mia(home)[0] == home["home"]
    assert cli.main(["household-manager", "st-ben"]) == 0
    assert "msg=" in ben.post(f"{PAGE}/close").headers["location"]


def test_deleting_an_account_says_who_is_left_and_the_operator_can_give_them(home, capsys):
    _alone_with_ben(home)
    cli.main(["delete-account", "st-ben", "--dry-run"])
    assert f"{home['mia']}  Mia st" in capsys.readouterr().out
    _enrol(home["ben"])
    page = _signed_in(home["ben"], mfa=True).get("/account/delete").text
    assert "Nobody would be left to look after Mia st" in page
    assert _mia(home) == (home["home"], home["ben"])       # only looked
    assert cli.main(["household-manager", "st-eve", "--person", str(home["mia"])]) == 1
    _delete(home["ben"])
    assert _mia(home) == (None, None)
    capsys.readouterr()
    cli.main(["household-manager", "--unclaimed"])
    assert f"{home['mia']}  Mia st" in capsys.readouterr().out
    assert cli.main(["household-manager", "st-eve", "--person", str(home["mia"])]) == 0
    assert _mia(home) == (None, home["eve"])
    # Hers now: nobody else's to be given again.
    assert cli.main(["household-manager", "st-ana", "--person", str(home["mia"])]) == 1
    # Nor while her account is only closed, which can be undone.
    with SessionLocal() as s:
        s.get(User, home["eve"]).is_active = False
        s.commit()
    capsys.readouterr()
    cli.main(["household-manager", "--unclaimed"])
    assert "Mia st" not in capsys.readouterr().out
    assert cli.main(["household-manager", "st-ana", "--person", str(home["mia"])]) == 1
    assert _mia(home) == (None, home["eve"])
    # Deleting an account that leaves nobody behind says nothing of it.
    assert "Nobody would be left" not in _signed_in(home["ana"], mfa=True).get("/account/delete").text


def test_an_admin_deleting_an_account_hears_how_many_not_who(home):
    _alone_with_ben(home)
    boss = _user("st-boss", admin=True)
    key, _ = _enrol(boss)
    r = _confirmed(boss, "st-boss", key).post(f"/users/{home['ben']}/delete",
                                              data={"confirm_username": "st-ben"})
    assert "1+without+a+login" in r.headers["location"] and "Mia" not in r.headers["location"]


@pytest.mark.parametrize("extra", [[], ["--with", "st-ben"]])
def test_the_operator_naming_a_closed_account_is_told_so(home, capsys, extra):
    if extra:
        _signed_in(home["eve"], mfa=False).post(f"{PAGE}/leave")
    with SessionLocal() as s:
        s.get(User, home["eve"]).is_active = False
        s.commit()
    assert cli.main(["household-manager", "st-eve", *extra]) == 1
    assert "st-eve's account is closed" in capsys.readouterr().out
    assert (_row(home, "eve") or ("member",))[0] == "member"


def test_something_that_changed_between_the_list_and_the_answer(home, monkeypatch):
    _planted(home)
    ana = _signed_in(home["ana"], mfa=True)

    def meanwhile(session, _links):
        session.query(HouseholdMember).filter_by(user_id=home["eve"]).update(
            {"role": "member", "made_with": None})
    monkeypatch.setattr(trip_links, "keep", meanwhile)
    r = _all_right(ana)
    assert r.status_code == 409 and "Something changed meanwhile. Look again." in r.text


# ------------------------------------------------------------------ the order things are held in
@pytest.fixture
def written():
    """The tables written to, in order."""
    seen = []

    def on(conn, cursor, statement, *_):
        if m := re.match(r"(?:UPDATE|DELETE FROM|INSERT INTO) (\w+)", statement):
            seen.append(m.group(1))
    event.listen(engine, "before_cursor_execute", on)
    yield seen
    event.remove(engine, "before_cursor_execute", on)


def test_a_proven_step_holds_the_household_before_its_people(home, written):
    """Closing it holds them in that order, so on Postgres each would wait for the other."""
    _with_a_password(home)
    _make(home, "eve")
    with SessionLocal() as s:
        ana = s.get(User, home["ana"])
        written.clear()
        households.step_proven(s, ana)
        s.rollback()
    assert written[0] == "households" and {"household_members", "traveler_identities"} <= set(written)


def test_deleting_an_account_holds_the_household_before_the_trips(home, written):
    """As approving a login does, which then changes who is on them."""
    _trip(home["eve"], home["mia"])
    with SessionLocal() as s:
        written.clear()
        account_purge.purge(s, home["eve"])
        s.rollback()
    assert written.index("households") < written.index("trip_travelers")


# ------------------------------------------------------------------ what the pages say
def test_the_household_page_says_who_can_still_confirm(home):
    _make(home, "ben")
    _signed_in(home["ana"], mfa=False).post(f"{PAGE}/leave")
    _require()
    only, other = "Only whoever runs the server", "has to confirm it with their second step"
    _enrol(home["ben"]), _enrol(home["eve"])
    ben, eve = (_signed_in(home[n], mfa=True) for n in ("ben", "eve"))
    assert other in (page := ben.get(PAGE).text) and only not in page
    assert "until a" in (page := eve.get(PAGE).text) and only not in page
    _delete(home["ana"])
    assert only in (page := ben.get(PAGE).text) and other not in page
    assert only in eve.get(PAGE).text


def test_whoever_approved_a_login_sees_whom_it_waits_for(home):
    _make(home, "ben", mfa=True)
    _trip(home["ana"], home["mia"])
    _trip(_user("st-cy"), home["mia"])
    ben = _signed_in(home["ben"], mfa=False)
    _approve(home, ben, "ben")
    page = ben.get(PAGE).text
    assert "st-kid, whose login you approved" in page
    assert re.search(r"st-ana, someone you don(&#39;|')t know here", page) and "st-cy" not in page
    assert "whose login you approved" not in _signed_in(home["ana"], mfa=False).get(PAGE).text
