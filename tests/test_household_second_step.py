"""SPEC-17 §3.2 with households (SPEC-16): a manager made with only somebody's
password doesn't keep a manager's powers past that person's second step. And what
else the review page lists: support access, trips nobody owns, what was done in
the household. All data is invented."""
import re
import sys
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import access_review, accounts_routes, cli, households, scope, second_step, support  # noqa: E402
from app.auth import RateLimiter  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.models import (AccountEvent, Household, HouseholdInvite, HouseholdMember,  # noqa: E402
                        TravelerIdentity, Trip, TripMember, User,
                        UserIntegration, UserMfa)
from tests.test_second_step import (PW, _access, _all_right, _browser, _enrol,  # noqa: E402
                                    _require, _signed_in, _sso, _user,
                                    mail)  # noqa: F401  (the server's settings, and its clean-up)

PAGE = "/settings/household"


def _clean():
    with SessionLocal() as s:
        ids = [i for (i,) in s.query(User.id).filter(User.username.like("st-%"))]
        homes = [h for (h,) in s.query(Household.id).filter(Household.name.like("St %"))]
        s.query(HouseholdInvite).filter(HouseholdInvite.household_id.in_(homes)).delete()
        s.query(HouseholdMember).filter(HouseholdMember.household_id.in_(homes)).delete()
        s.query(TravelerIdentity).filter(TravelerIdentity.owner_id.in_(ids)).delete()
        s.query(UserIntegration).filter(UserIntegration.user_id.in_(ids)).delete()
        s.query(Household).filter(Household.id.in_(homes)).delete()
        s.query(Trip).filter(Trip.name.like("St ownerless%")).delete()
        s.commit()


@pytest.fixture(autouse=True)
def home(mail):  # noqa: F811
    """st-ana started a household with a child, Mia; st-eve and st-ben are members."""
    _clean()
    households._told = RateLimiter(20, 24 * 3600)
    ids = {n: _user(f"st-{n}") for n in ("ana", "eve", "ben")}
    with SessionLocal() as s:
        households.create(s, s.get(User, ids["ana"]), "St family")
        ids["home"] = s.get(HouseholdMember, ids["ana"]).household_id
        ids["mia"] = households.add_person(s, s.get(User, ids["ana"]), "Mia st")
        for n in ("eve", "ben"):
            s.add(HouseholdMember(user_id=ids[n], household_id=ids["home"], role="member"))
        s.commit()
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
    assert _row(home, "ben") == ("manager", home["ana"], None)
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
def test_whoever_was_put_out_takes_the_household_back(home, gone):
    """The thief made Eve a manager, then used Ana's password to step her down."""
    _make(home, "eve")
    assert "msg=" in _signed_in(home["ana"], mfa=False).post(f"{PAGE}/{gone}").headers["location"]
    _enrol(home["ana"])
    assert not _acts(home, "eve")
    ana = _signed_in(home["ana"], mfa=True)
    assert "St family" in _access(ana)[0] and "can do nothing there" in _access(ana)[0]
    r = ana.post("/account/access", data={"remove": f"manager:{home['eve']}"})
    assert r.status_code == 200 and "Removed." in r.text
    assert _row(home, "eve") == ("member", None, None)
    assert _row(home, "ana") == ("manager", home["ana"], "step") and _acts(home, "ana")


def test_a_password_alone_answers_nothing(home):
    _make(home, "eve")
    thief = _signed_in(home["ana"], mfa=False)
    r = thief.post("/account/access", data={"remove": f"manager:{home['eve']}"})
    assert r.status_code == 403
    for what in ("confirm", "refuse"):
        assert "err=" in thief.post(f"{PAGE}/members/{home['eve']}/{what}").headers["location"]
    assert _row(home, "eve") == ("manager", home["ana"], None)


def test_the_operator_is_the_way_out_when_nobody_can_answer(home, capsys):
    _planted(home)
    with SessionLocal() as s:
        s.query(UserMfa).filter_by(user_id=home["ana"]).delete()
        s.commit()
    with SessionLocal() as s:                               # Ana's account goes
        households.account_deleted(s, home["ana"])
        s.commit()
    assert _row(home, "eve") == ("manager", None, "paused") and not _acts(home, "eve")
    eve = _signed_in(home["eve"], mfa=False)
    assert "whoever+runs+the+server" in eve.post(f"{PAGE}/leave").headers["location"]
    assert cli.main(["household-manager", "st-nobody"]) == 1
    assert cli.main(["household-manager", "st-ben"]) == 0
    assert _acts(home, "ben") and not _acts(home, "eve")
    out = _user("st-out")
    assert cli.main(["household-manager", "st-out"]) == 1
    assert cli.main(["household-manager", "st-out", "--with", "st-ben"]) == 0
    with SessionLocal() as s:
        assert s.get(HouseholdMember, out).role == "manager"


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
            households._tell_managers(s, home["home"], "x")
        assert len(mail) == 20
        households._told = RateLimiter(20, 24 * 3600)
        s.get(User, home["ana"]).email_unproven_at = second_step._now()
        s.commit()
        mail.clear()
        households._tell_managers(s, home["home"], "x")
    assert mail == []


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
