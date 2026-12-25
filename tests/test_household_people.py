"""SPEC-16 §3, §4, §6: people without a login in a household. Its managers look
after them and nobody else does, on the web and in the API; what happens to them
when someone leaves, closes it or is deleted; and a child who gets a login, whose
trips outside the household wait for their owner. All data is invented."""
import html
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

pytest.importorskip("fastapi")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import acting, api_v1, archive, authn, cli, crossed, households, scope, trip_sharing  # noqa: E402
from app import account_purge  # noqa: E402
from app import models as m  # noqa: E402
from app import accounts_routes  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.trips import who as who_svc  # noqa: E402

from tests.test_households import _at_once, _err, _just_before_the_lock, _purge  # noqa: E402
from tests.test_households import w as _household_world  # noqa: E402

API = "/api/v1/me/household/people"
DP, PP = "/api/v1/me/discovery-profile", "/api/v1/me/packing-profile"
PROFILES = (m.HomeProfile, m.PackingProfile, m.DiscoveryProfile)


@pytest.fixture
def w(_household_world):
    """Ana manages, with Ben as the other manager. Neither is a server admin."""
    world = _household_world
    accounts_routes._ask_limiter._hits.clear()        # every test asks from one address
    world.create()
    world.join("ben")
    world.post("ana", f"members/{world.ids['ben']}/manager")
    before = _all_travellers()
    yield world
    # A person can end up ownerless, or on another account's list: by id.
    with SessionLocal() as s:
        new = _all_travellers() - before
        for M in (*PROFILES, m.TripTraveler, m.RosterWait):
            s.query(M).filter(M.traveler_id.in_(new)).delete(synchronize_session=False)
        s.query(m.TravelerIdentity).filter(m.TravelerIdentity.id.in_(new)
                                           ).delete(synchronize_session=False)
        s.commit()


def _all_travellers():
    with SessionLocal() as s:
        return {t for (t,) in s.query(m.TravelerIdentity.id)}


def person(w, name="Mia", by="ana"):
    """Added on the page; their id."""
    before = _all_travellers()
    r = w.post(by, "people", name=f"{name} {w.tag}")
    assert not _err(r), r.headers["location"]
    return (_all_travellers() - before).pop()


def row(tid):
    with SessionLocal() as s:
        t = s.get(m.TravelerIdentity, tid)
        if t is not None:
            s.expunge(t)
        return t


def fill(w, tid, by="ana", tag="hazelnut"):
    """A home, travel details, packing and preferences, through the pages."""
    h = {"headers": w.heads[by]}
    out = [
        w.client.post(f"/review/home?for={tid}", **h, data={
            "kind": "home_airport", "label": f"{tag} home", "iata": "YYZ"}),
        w.client.post(f"/trips/settings/travel-profile?for={tid}", **h, data={
            "nationality": "ca", "base_currency": "CAD", "notes": f"{tag} notes"}),
        w.client.post(f"/trips/settings/packing-profile?for={tid}", **h, data={
            "style": "neutral", "footwear": "varied"}),
        w.client.post(f"/trips/settings/discovery-profile?for={tid}", **h, data={
            "allergies": tag, "budget_ceiling": "0", "mobility": "no_limits"})]
    return [r.status_code for r in out]


def stored(tid):
    """How many homes, packing and preference rows they have."""
    with SessionLocal() as s:
        return [s.query(M).filter_by(traveler_id=tid).count() for M in PROFILES]


def allergies(tid):
    with SessionLocal() as s:
        p = s.query(m.DiscoveryProfile).filter_by(traveler_id=tid).one_or_none()
        return p and p.values["food"]["allergies"]


def trip(w, owner, *travellers, name="Lakes"):
    with SessionLocal() as s:
        t = m.Trip(name=f"{name} {w.tag}", owner_id=owner and w.ids[owner],
                   start_date="2031-06-01", end_date="2031-06-05")
        s.add(t)
        s.flush()
        for tid in travellers:
            s.add(m.TripTraveler(trip_id=t.id, traveler_id=tid))
        s.commit()
        return t.id


def bearer(w, who):
    with SessionLocal() as s:
        return {"Authorization": f"Bearer {authn.issue_access_token(s.get(m.User, w.ids[who]))}"}


def sees(w, who, trip_id):
    return w.client.get(f"/trips/{trip_id}", headers=w.heads[who]).status_code == 200


def ask_for(w, who, name, manager="ana"):
    """`who` says on their account page that they are `name`, and that `manager`
    plans their trips."""
    return w.client.post("/account/traveller", headers=w.heads[who], data={
        "new_traveler": name, "household_manager": manager and w.name(manager), "next": "/"})


def child_login(w, tid, who="sam", by="ana"):
    ask_for(w, who, row(tid).display_name)
    r = w.post(by, f"people/{tid}/login/{w.ids[who]}/approve")
    assert not _err(r), r.headers["location"]


# ------------------------------------------------------------------ a family, end to end
def test_two_parents_look_after_two_children_and_neither_is_an_admin(w):
    mia, leo = person(w, "Mia"), person(w, "Leo", by="ben")
    assert row(mia).owner_id == w.ids["ana"] and row(leo).owner_id == w.ids["ben"]
    assert fill(w, mia, by="ana") == fill(w, leo, by="ben") == [200] * 4
    # Each parent opens and changes the other's entry too.
    assert fill(w, mia, by="ben", tag="sesame") == [200] * 4
    assert allergies(mia) == "sesame" and allergies(leo) == "hazelnut"
    assert row(mia).nationality == "CA" and stored(mia) == [2, 1, 1]
    for who in ("ana", "ben"):
        page = w.client.get(f"/trips/settings/discovery-profile?for={mia}",
                            headers=w.heads[who]).text
        assert "as a household manager" in page and "sesame" in page
        # They can be picked for a trip, and going on one shares nothing by itself.
        with SessionLocal() as s:
            assert mia in scope.visible_traveler_ids(s, s.get(m.User, w.ids[who]))
    lakes = trip(w, "ana")
    r = w.client.post(f"/trips/{lakes}/travelers", headers=w.heads["ana"],
                      data={"traveler_id": leo})
    assert r.status_code == 200 and f"Leo {w.tag}" in r.text
    assert not sees(w, "ben", lakes)
    # None of it landed on the parents.
    assert stored(w.travellers["ana"]) == stored(w.travellers["ben"]) == [0, 0, 0]


# ------------------------------------------------------------------ who may
def test_only_the_households_managers_act_for_them(w, monkeypatch):
    """A plain member, another household's manager, an admin and a stranger: a 404
    for the change, and it doesn't land on their own profile instead."""
    mia = person(w)
    fill(w, mia)
    w.join("sam")
    w.create("cam", "Another family")
    for who in ("sam", "cam", "ada"):
        assert fill(w, mia, by=who, tag="hostile") == [404] * 4
        assert "hazelnut" not in w.client.get(f"/trips/settings/discovery-profile?for={mia}",
                                          headers=w.heads[who]).text
        api = bearer(w, who)
        for path in (DP, f"{DP}/editor", PP):
            assert w.client.get(f"{path}?for={mia}", headers=api).status_code == 404
        assert w.client.patch(f"{DP}?for={mia}", headers=api, json={"notes": "x"}
                              ).status_code == 404
        assert w.client.patch(f"{PP}?for={mia}", headers=api, json={}).status_code == 404
    assert allergies(mia) == "hazelnut" and stored(mia) == [1, 1, 1]
    assert stored(w.travellers["cam"]) == [0, 0, 0]
    # Another manager can't act for someone with an account either.
    assert fill(w, w.travellers["ben"]) == [404] * 4


def test_members_see_names_and_nobody_outside_sees_anything(w):
    mia = person(w)
    fill(w, mia)
    w.join("sam")
    page = w.page("sam")
    assert f"Mia {w.tag}" in page and f"for={mia}" not in page and "/people" not in page
    out = w.client.get(API, headers=bearer(w, "sam")).json()
    assert out == {"can_manage": False, "can_bring": [],
                   "people": [{"id": mia, "name": f"Mia {w.tag}"}]}
    with SessionLocal() as s:
        for who in ("sam", "cam", "ada"):
            assert mia not in scope.visible_traveler_ids(s, s.get(m.User, w.ids[who]))
    for who in ("cam", "ada"):
        assert f"Mia {w.tag}" not in w.page(who)
        assert w.client.get(API, headers=bearer(w, who)).status_code == 404
        assert f"Mia {w.tag}" not in w.client.get("/users", headers=w.heads["ada"]).text


@pytest.mark.parametrize("path", ["people", "people/bring", "people/{p}/rename",
                                  "people/{p}/remove", "people/{p}/hand-back",
                                  "people/{p}/login/{u}/approve", "people/{p}/login/{u}/decline"])
def test_only_a_manager_changes_who_is_there(w, path):
    mia = person(w)
    fill(w, mia)
    w.join("cam")
    ask_for(w, "sam", f"Mia {w.tag}")
    url = path.format(p=mia, u=w.ids["sam"])
    data = {"name": f"Changed {w.tag}", "traveler_id": w.travellers["cam"]}
    assert w.post("cam", url, **data).status_code == 403
    assert w.post("ada", url, **data).status_code == 404
    w.post("cam", "leave")
    w.create("cam", "Another family")
    if "{p}" in path:
        assert w.post("cam", url, **data).status_code == 404
    assert row(mia).display_name == f"Mia {w.tag}" and row(mia).household_id
    assert stored(mia) == [1, 1, 1] and len(households_people(w)) == 1
    with SessionLocal() as s:
        assert s.get(m.User, w.ids["sam"]).requested_traveler_id == mia


def households_people(w, who="ana"):
    with SessionLocal() as s:
        return [t.id for t in households.people(s, w.member(who).household_id)]


def test_an_admin_keeps_todays_people_and_gains_none(w):
    """Outside a household an admin still acts for a traveller without a login
    that belongs to nobody (D-265); the household's are its managers'."""
    with SessionLocal() as s:
        loose = m.TravelerIdentity(display_name=f"Loose {w.tag}", kind="guest")
        s.add(loose)
        s.commit()
        loose = loose.id
    assert fill(w, loose, by="ada") == [200] * 4
    assert fill(w, loose, by="ana") == [404] * 4
    mia = person(w)
    w.join("ada")
    assert fill(w, mia, by="ada") == [404] * 4                # a member, and an admin
    w.post("ana", f"members/{w.ids['ada']}/manager")
    assert fill(w, mia, by="ada") == [200] * 4                # as a manager


def test_stepping_down_ends_it_even_for_who_added_them(w):
    mia = person(w)
    fill(w, mia)
    w.post("ana", "step-down")
    assert fill(w, mia, tag="late") == [404] * 4              # a page opened before
    assert allergies(mia) == "hazelnut" and stored(w.travellers["ana"]) == [0, 0, 0]
    assert row(mia).owner_id == w.ids["ana"]                  # they'd get them back


# ------------------------------------------------------------------ at the same moment
def test_a_manager_who_steps_down_first_writes_nothing(w, monkeypatch):
    """The step-down lands after the page checked and before it holds the household."""
    mia = person(w)
    ana = SimpleNamespace(id=w.ids["ana"], passed_second_step=False)
    _just_before_the_lock(monkeypatch, lambda s: households.step_down(s, ana))
    assert fill(w, mia)[0] == 404
    assert stored(mia) == [0, 0, 0]


def test_a_child_linked_first_is_written_to_by_nobody(w, monkeypatch):
    mia = person(w)
    ask_for(w, "sam", f"Mia {w.tag}")
    ben = SimpleNamespace(id=w.ids["ben"], passed_second_step=False)
    _just_before_the_lock(
        monkeypatch, lambda s: households.approve_link(s, ben, mia, w.ids["sam"]))
    assert fill(w, mia)[0] == 404 and stored(mia) == [0, 0, 0]


def test_a_write_and_a_step_down_at_once(w):
    """Whichever is first, the answer and what is stored agree."""
    mia = person(w)

    def write(s):
        ana = s.get(m.User, w.ids["ana"])
        if acting.hold(s, ana, mia) is None:
            raise households.NotManager
        s.add(m.HomeProfile(traveler_id=mia, kind="residence", label="once", lat=1.0, lon=1.0))
        s.commit()
    out = _at_once(write, lambda s: households.step_down(s, SimpleNamespace(id=w.ids["ana"], passed_second_step=False)))
    assert out[1] is None and w.role("ana") == "member"
    assert stored(mia)[0] == (1 if out[0] is None else 0)


def test_two_accounts_cant_both_become_one_child(w):
    mia = person(w)
    for who in ("sam", "ada"):
        ask_for(w, who, f"Mia {w.tag}")
    out = _at_once(*(lambda s, by=by, who=who: households.approve_link(
        s, SimpleNamespace(id=w.ids[by], passed_second_step=False), mia, w.ids[who])
        for by, who in (("ana", "sam"), ("ben", "ada"))))
    assert sorted(type(x).__name__ for x in out) == ["NoneType", "NotFound"]
    with SessionLocal() as s:
        assert s.query(m.User).filter_by(traveler_id=mia).count() == 1
        assert s.query(m.User).filter_by(requested_traveler_id=mia).count() == 0


# ------------------------------------------------------------------ adding, changing, removing
@pytest.mark.parametrize("name", ["", "  ", "x" * 129, "two\nlines", "bidi\u202eeman"])
def test_a_person_needs_a_plain_name(w, name):
    mia = person(w)
    assert _err(w.post("ana", "people", name=name))
    assert _err(w.post("ana", f"people/{mia}/rename", name=name))
    assert households_people(w) == [mia] and row(mia).display_name == f"Mia {w.tag}"


def test_names_are_text_and_ids_are_checked(w):
    mia = person(w)
    evil = f"<b onclick=x>{w.tag}</b>"
    assert not _err(w.post("ana", f"people/{mia}/rename", name=evil))
    assert evil not in w.page("ana") and html.escape(evil) in w.page("ana")
    for bad in ("0", "-1", "99999999999999999999", "x"):
        assert w.post("ana", f"people/{bad}/remove").status_code == 422
        assert w.client.post(f"/review/home?for={bad}", headers=w.heads["ana"],
                             data={"kind": "home_airport", "label": "x", "iata": "YYZ"}
                             ).status_code == 404
    assert w.post("ana", "leave", copies="99999999999999999999").status_code == 422
    assert w.role("ana") == "manager" and stored(w.travellers["ana"]) == [0, 0, 0]


def test_a_name_is_used_once_there_and_there_is_a_limit(w, monkeypatch):
    mia, leo = person(w), person(w, "Leo")
    assert _err(w.post("ana", "people", name=f"Mia {w.tag}"))
    assert _err(w.post("ana", f"people/{leo}/rename", name=f"Mia {w.tag}"))
    assert row(leo).display_name == f"Leo {w.tag}"
    r = w.client.post(f"/trips/settings/travel-profile?for={leo}", headers=w.heads["ana"],
                      data={"display_name": f"mia {w.tag}"})
    assert r.status_code == 200 and row(leo).display_name == f"Leo {w.tag}"
    monkeypatch.setattr(households, "MAX_PEOPLE", 2)
    assert _err(w.post("ben", "people", name=f"Third {w.tag}"))
    assert sorted(households_people(w)) == sorted([mia, leo])


def test_bringing_in_takes_only_your_own_travellers_without_a_login(w):
    def made(by, **kw):
        with SessionLocal() as s:
            t = m.TravelerIdentity(display_name=f"Gran {by} {len(kw)} {w.tag}",
                                   kind=kw.pop("kind", "guest"), owner_id=w.ids[by], **kw)
            s.add(t)
            s.commit()
            return t.id
    mine = made("ana", generic=True)                          # a guest typed on a trip (D-100)
    for tid in (made("cam"), made("ben"), w.travellers["ana"], w.travellers["cam"], 2**30):
        assert w.post("ana", "people/bring", traveler_id=tid).status_code == 404
    assert households_people(w) == []
    assert not _err(w.post("ana", "people/bring", traveler_id=mine))
    assert households_people(w) == [mine] and row(mine).generic is False
    assert fill(w, mine, by="ben") == [200] * 4
    assert w.post("ana", "people/bring", traveler_id=mine).status_code == 404


def test_deleting_someone_leaves_their_name_on_trips_and_nothing_else(w):
    mia, leo = person(w), person(w, "Leo")
    for t in (mia, leo):
        fill(w, t)
    lakes = trip(w, "cam", mia, w.travellers["cam"])
    ask_for(w, "sam", f"Mia {w.tag}")
    assert not _err(w.post("ben", f"people/{mia}/remove"))
    assert not _err(w.post("ben", f"people/{leo}/remove"))
    assert households_people(w) == [] and stored(mia) == stored(leo) == [0, 0, 0]
    left = row(mia)
    assert row(leo) is None and left.display_name == f"Mia {w.tag}"
    assert (left.nationality, left.notes, left.base_currency, left.household_id) == (None,) * 4
    assert f"Mia {w.tag}" in w.client.get(f"/trips/{lakes}", headers=w.heads["cam"]).text
    with SessionLocal() as s:
        assert s.get(m.User, w.ids["sam"]).requested_traveler_id is None


def test_handing_back_gives_them_to_who_added_them_with_everything(w):
    mia = person(w)
    fill(w, mia)
    assert not _err(w.post("ben", f"people/{mia}/hand-back"))
    back = row(mia)
    assert back.household_id is None and back.owner_id == w.ids["ana"]
    assert stored(mia) == [1, 1, 1] and back.nationality == "CA"
    assert fill(w, mia, by="ben") == fill(w, mia, by="ana") == [404] * 4
    assert not _err(w.post("ana", "people/bring", traveler_id=mia))      # and in again


def test_handing_back_someone_whose_manager_is_closed(w):
    """They'd be out of everyone's reach, so the one who does it gets them."""
    mia = person(w)
    with SessionLocal() as s:
        s.get(m.User, w.ids["ana"]).is_active = False
        s.commit()
    w.post("ben", f"people/{mia}/hand-back")
    assert row(mia).owner_id == w.ids["ben"]


# ------------------------------------------------------------------ leaving, closing, deleting
def test_leaving_keeps_them_for_the_other_parent_and_a_copy_for_the_one_going(w):
    mia, leo = person(w), person(w, "Leo")
    for t in (mia, leo):
        fill(w, t)
    lakes = trip(w, "ana", mia)
    before = _all_travellers()
    assert not _err(w.post("ana", "leave", copies=[mia]))
    (twin,) = _all_travellers() - before
    assert {row(t).owner_id for t in (mia, leo)} == {w.ids["ben"]}
    assert sorted(households_people(w, "ben")) == sorted([mia, leo])
    copy = row(twin)
    assert (copy.owner_id, copy.household_id, copy.display_name, copy.nationality, copy.notes
            ) == (w.ids["ana"], None, f"Mia {w.tag}", "CA", "hazelnut notes")
    assert stored(twin) == stored(mia) == [1, 1, 1] and allergies(twin) == "hazelnut"
    fill(w, mia, by="ben", tag="sesame")                      # separate from here on
    assert allergies(twin) == "hazelnut"
    with SessionLocal() as s:                                 # no trip moved, none gained
        assert [r.trip_id for r in s.query(m.TripTraveler).filter_by(traveler_id=mia)] == [lakes]
        assert s.query(m.TripTraveler).filter_by(traveler_id=twin).count() == 0


def test_a_copy_is_a_managers_and_of_someone_there(w):
    mia = person(w)
    w.join("sam")
    before = _all_travellers()
    assert w.post("sam", "leave", copies=[mia]).status_code == 403
    assert w.post("ana", "leave", copies=[mia, w.travellers["cam"]]).status_code == 404
    assert w.role("sam") == "member" and w.role("ana") == "manager"
    assert _all_travellers() == before


def test_taking_over_someone_with_a_name_already_used(w):
    """Names are unique per owner (D-265) again once they leave the household. In
    it, Ben's own Mia is nothing the others are shown."""
    mia = person(w)
    with SessionLocal() as s:
        s.add(m.TravelerIdentity(display_name=f"Mia {w.tag}", kind="guest", owner_id=w.ids["ben"]))
        s.commit()
    w.post("ana", "leave")
    assert (row(mia).owner_id, row(mia).display_name) == (w.ids["ben"], f"Mia {w.tag}")
    w.post("ben", f"people/{mia}/hand-back")
    assert row(mia).display_name == f"Mia {w.tag} (2)"


def test_closing_gives_each_to_who_added_them(w):
    mia, leo = person(w), person(w, "Leo", by="ben")
    before = _all_travellers()
    assert not _err(w.post("ana", "close", copies=[mia, leo]))
    assert (row(mia).owner_id, row(leo).owner_id) == (w.ids["ana"], w.ids["ben"])
    assert row(mia).household_id is None and row(leo).household_id is None
    (twin,) = _all_travellers() - before                      # her own she has already
    assert (row(twin).display_name, row(twin).owner_id) == (f"Leo {w.tag}", w.ids["ana"])


def test_a_member_taken_out_who_added_someone(w):
    mia = person(w)
    w.post("ana", "step-down")
    w.post("ben", f"members/{w.ids['ana']}/remove")
    assert row(mia).owner_id == w.ids["ben"] and households_people(w, "ben") == [mia]


def test_deleting_the_account_that_added_them_keeps_them_for_the_household(w):
    mia, leo = person(w), person(w, "Leo", by="ben")
    fill(w, mia)
    trip(w, "ana", mia, w.travellers["ana"])                  # goes with her: nobody else on it
    _purge(w, "ana")
    assert row(mia).owner_id == w.ids["ben"] and stored(mia) == [1, 1, 1]
    assert sorted(households_people(w, "ben")) == sorted([mia, leo])
    w.join("cam", by="ben")
    _purge(w, "ben")                                          # a member takes over, and them
    assert w.role("cam") == "manager" and row(mia).owner_id == w.ids["cam"]
    _purge(w, "cam")                                          # nobody is left
    assert row(mia) is None and row(leo) is None and stored(mia) == [0, 0, 0]


def test_deleting_who_added_them_after_they_stepped_down(w):
    mia = person(w)
    fill(w, mia)
    w.post("ana", "step-down")
    _purge(w, "ana")
    assert row(mia).owner_id == w.ids["ben"] and households_people(w, "ben") == [mia]
    assert stored(mia) == [1, 1, 1]


def test_what_was_entered_for_them_never_passes_to_someone_outside(w):
    """The last of the household goes, and Mia is on Cam's trip: a name for him."""
    mia = person(w)
    fill(w, mia)
    trip(w, "cam", mia, w.travellers["cam"])
    w.create("cam", "Another family")
    person(w, by="cam")                                       # he has a Mia of his own
    w.post("ana", "close")
    _purge(w, "ana")
    left = row(mia)
    assert left.owner_id == w.ids["cam"] and left.display_name == f"Mia {w.tag} (2)"
    assert stored(mia) == [0, 0, 0] and left.nationality is None and left.notes is None


# ------------------------------------------------------------------ a child gets a login
def test_a_manager_answers_and_no_admin_hears_of_it(w, monkeypatch):
    from app import notify
    sent = []
    monkeypatch.setattr(accounts_routes, "send_email", lambda to, *a, **k: sent.append(to))
    monkeypatch.setattr(notify, "notify_admins", lambda *a, **k: sent.append("admins"),
                        raising=False)
    mia = person(w)
    with SessionLocal() as s:
        s.get(m.User, w.ids["ada"]).traveler_id = w.travellers["cam"]
        s.get(m.User, w.ids["cam"]).traveler_id = None
        s.commit()
    r = ask_for(w, "sam", f"mia {w.tag}")
    assert r.status_code == 200 and sorted(sent) == sorted([w.mail("ana"), w.mail("ben")])
    assert "You asked the people who plan your trips" in w.client.get(
        "/account/traveller", headers=w.heads["sam"]).text
    for who in ("ana", "ben"):
        assert w.name("sam") in w.client.get("/", headers=w.heads[who]).text
        assert "Link them" in w.page(who)
    # An admin isn't shown it, and can't answer it or link the child another way.
    users = w.client.get("/users", headers=w.heads["ada"]).text
    assert f"Mia {w.tag}" not in users
    for path, data in ((f"/users/{w.ids['sam']}/traveler/approve", {}),
                       (f"/users/{w.ids['sam']}/traveler/dismiss", {}),
                       (f"/users/{w.ids['sam']}/traveler", {"traveler_id": mia})):
        r = w.client.post(path, headers=w.heads["ada"], data=data)
        assert r.status_code == 303 and "err=" in r.headers["location"], path
        assert "Mia" not in r.headers["location"]
    with SessionLocal() as s:
        sam = s.get(m.User, w.ids["sam"])
        assert (sam.traveler_id, sam.requested_traveler_id) == (None, mia)
    assert not _err(w.post("ben", f"people/{mia}/login/{w.ids['sam']}/decline"))
    assert _err(w.post("ben", f"people/{mia}/login/{w.ids['sam']}/approve"))
    with SessionLocal() as s:
        assert s.get(m.User, w.ids["sam"]).traveler_id is None


def test_no_other_way_links_a_household_person(w, capsys):
    mia = person(w)
    with SessionLocal() as s:
        with pytest.raises(authn.InHousehold):
            authn.resolve_traveler(s, traveler_id=mia, new_name=None)
        # A typed name makes someone new: it doesn't pick the child.
        assert authn.resolve_traveler(s, traveler_id=None, new_name=f"mia {w.tag}",
                                      reuse_existing=True) != mia
        s.rollback()
    assert cli.main(["link-traveler", w.name("sam"), str(mia)]) == 1
    assert cli.main(["create-user", f"hh-new-{w.tag}", "--password", "Long-enough-pw-1",
                     "--traveler", str(mia)]) == 1
    capsys.readouterr()
    with SessionLocal() as s:
        assert s.query(m.User).filter_by(traveler_id=mia).count() == 0
        assert s.query(m.User).filter_by(username=f"hh-new-{w.tag}").count() == 0


def test_someone_outside_a_household_is_still_an_admins_to_link(w):
    with SessionLocal() as s:
        loose = m.TravelerIdentity(display_name=f"Loose {w.tag}", kind="guest")
        s.add(loose)
        s.commit()
        loose = loose.id
    w.client.post("/account/traveller/request", headers=w.heads["sam"],
                  data={"name": f"Loose {w.tag}"})
    assert "Link them" not in w.page("ana")
    assert w.post("ana", f"people/{loose}/login/{w.ids['sam']}/approve").status_code == 404
    r = w.client.post(f"/users/{w.ids['sam']}/traveler/approve", headers=w.heads["ada"])
    assert "msg=" in r.headers["location"]
    with SessionLocal() as s:
        assert s.get(m.User, w.ids["sam"]).traveler_id == loose


def requested(w, who="sam"):
    with SessionLocal() as s:
        u = s.get(m.User, w.ids[who])
        return u.requested_traveler_id, u.requested_household_id


def test_a_name_alone_reaches_no_household(w):
    """The name counts as free: Sam isn't told there is a Mia, and becomes one."""
    mia, _leo = person(w), person(w, "Leo")
    r = w.client.post("/account/traveller", headers=w.heads["sam"],
                      data={"new_traveler": f"mia {w.tag}", "next": "/"})
    assert r.status_code == 303 and r.headers["location"] == "/"
    with SessionLocal() as s:
        mine = s.get(m.User, w.ids["sam"]).traveler_id
    assert mine != mia and row(mine).display_name == f"mia {w.tag}"
    assert "Link them" not in w.page("ana")
    # Nor does renaming yourself.
    r = w.client.post("/trips/settings/travel-profile", headers=w.heads["cam"],
                      data={"display_name": f"Leo {w.tag}"})
    assert "already a traveller" not in r.text
    assert row(w.travellers["cam"]).display_name == f"Leo {w.tag}"


def test_only_the_household_of_the_manager_named_is_asked(w):
    """A stranger with an Emma of their own never hears of somebody else's Emma."""
    w.create("cam", "Another family")
    theirs, ours = person(w, "Emma", by="cam"), person(w, "Emma")
    ask_for(w, "sam", f"Emma {w.tag}")
    assert requested(w)[0] == ours and w.name("sam") not in w.page("cam")
    assert w.post("cam", f"people/{theirs}/login/{w.ids['sam']}/approve"
                  ).headers["location"].count("err=")
    ask_for(w, "sam", f"Emma {w.tag}", "cam")
    assert requested(w)[0] == theirs and w.name("sam") not in w.page("ana")


def test_someone_in_the_household_needs_no_field(w):
    w.create("cam", "Another family")
    person(w, by="cam")
    mia = person(w)
    w.join("sam")
    r = w.client.post("/account/traveller", headers=w.heads["sam"],
                      data={"new_traveler": f"mia {w.tag}"})
    assert r.status_code == 200 and f"already a Mia {w.tag}" in r.text
    w.client.post("/account/traveller/request", headers=w.heads["sam"],
                  data={"name": f"Mia {w.tag}"})
    assert requested(w)[0] == mia and w.name("sam") in w.page("ben")
    assert not _err(w.post("ben", f"people/{mia}/login/{w.ids['sam']}/approve"))
    assert households_people(w) == [] and w.role("sam") == "member"


@pytest.mark.parametrize("wrong", ["name", "username", "a member", "closed"])
def test_a_wrong_answer_looks_like_a_right_one(w, monkeypatch, wrong):
    """On the page, on the next visit, in the log, and after the managers say no."""
    sent = []
    monkeypatch.setattr(accounts_routes, "send_email", lambda to, *a, **k: sent.append(to))
    mia = person(w)
    w.join("cam")
    name = f"Nobody {w.tag}" if wrong == "name" else f"Mia {w.tag}"
    by = {"name": "ana", "username": "nobody", "a member": "cam", "closed": "gone"}[wrong]
    with SessionLocal() as s:                                # two accounts alike
        s.get(m.User, w.ids["ada"]).is_admin = False
        s.commit()

    def visit(who):
        text = w.client.get("/account/traveller", headers=w.heads[who]).text
        return text.replace(w.name(who), "X").replace(w.mail(who), "X")

    right, bad = ask_for(w, "sam", f"Mia {w.tag}"), ask_for(w, "ada", name, by)
    told = list(sent)
    assert sorted(told) == sorted([w.mail("ana"), w.mail("ben")])
    assert right.status_code == bad.status_code == 200
    assert (right.text.replace(w.name("sam"), "X").replace(w.mail("sam"), "X")
            == bad.text.replace(w.name("ada"), "X").replace(w.mail("ada"), "X"))
    assert requested(w) == (mia, w.member("ana").household_id)
    assert requested(w, "ada") == (None, None)
    assert visit("sam") == visit("ada")
    assert not _err(w.post("ana", f"people/{mia}/login/{w.ids['sam']}/decline"))
    assert visit("sam") == visit("ada") and "You asked the people" in visit("sam")
    assert [a for a, _ in w.log("sam")] == [a for a, _ in w.log("ada")] == ["link_requested"]
    # An admin can't tell them apart either.
    with SessionLocal() as s:
        s.get(m.User, w.ids["cam"]).is_admin = True
        s.commit()
    ask_for(w, "sam", f"Mia {w.tag}")
    said = [[w.client.post(f"/users/{w.ids[who]}/traveler/{how}", headers=w.heads["cam"]
                           ).headers["location"] for how in ("approve", "dismiss")]
            for who in ("sam", "ada")]
    assert said[0] == said[1] and requested(w)[0] == mia


def test_asking_again_mails_nobody_twice_and_is_limited(w, monkeypatch):
    sent = []
    monkeypatch.setattr(accounts_routes, "send_email", lambda to, *a, **k: sent.append(to))
    monkeypatch.setattr(accounts_routes._ask_limiter, "limit", 5)
    mia, leo = person(w), person(w, "Leo")
    for name in ("Mia", "Leo", "Mia", "Leo"):
        ask_for(w, "sam", f"{name} {w.tag}")
    assert len(sent) == 2 and requested(w)[0] == leo
    w.client.post("/account/traveller/request/cancel", headers=w.heads["sam"])
    assert requested(w) == (None, None)
    ask_for(w, "sam", f"Mia {w.tag}")
    assert len(sent) == 2 and requested(w)[0] == mia
    for name in ("Leo", "Nobody"):                           # over the limit, right or wrong
        r = ask_for(w, "sam", f"{name} {w.tag}")
        assert r.status_code == 303 and "too+many" in r.headers["location"]
    assert requested(w)[0] == mia
    assert "Type+your+name" in ask_for(w, "sam", " ").headers["location"]


def test_a_request_is_for_one_household_only(w):
    """It doesn't pass to an admin with someone handed back, nor to a household
    with someone brought in."""
    mia = person(w)
    ask_for(w, "sam", f"Mia {w.tag}")
    w.post("ana", f"people/{mia}/hand-back")
    users = w.client.get("/users", headers=w.heads["ada"]).text
    assert f"/users/{w.ids['sam']}/traveler/approve" not in users
    assert "err=" in w.client.post(f"/users/{w.ids['sam']}/traveler/approve",
                                   headers=w.heads["ada"]).headers["location"]
    w.client.post("/account/traveller/request/cancel", headers=w.heads["sam"])
    w.client.post("/account/traveller/request", headers=w.heads["sam"],
                  data={"name": f"Mia {w.tag}"})
    assert requested(w) == (mia, None)
    w.post("ana", "people/bring", traveler_id=mia)
    assert w.name("sam") not in w.page("ana")
    assert _err(w.post("ana", f"people/{mia}/login/{w.ids['sam']}/approve"))


def test_signing_up_can_say_who_plans_their_trips(w, monkeypatch):
    """Open registration and a first SSO sign-in take the same field."""
    mia, leo = person(w), person(w, "Leo")
    monkeypatch.setattr(settings, "auth_registration_open", True)
    new = f"hh-child-{w.tag}"
    assert 'name="household_manager"' in w.client.get("/register").text
    r = w.client.post("/register", data={
        "username": new, "password": "Long-enough-pw-1", "email": f"{new}@example.test",
        "new_traveler": f"Mia {w.tag}", "household_manager": w.name("ana")})
    assert r.status_code == 200 and "You asked the people" in r.text
    w.client.cookies.clear()
    with SessionLocal() as s:
        sso = authn.provision_oidc_user(s, sub=f"sub-{w.tag}", username=f"hh-sso-{w.tag}")
        kid = s.query(m.User).filter_by(username=new).one()
        w.ids.update(kid=kid.id, sso=sso.id)
        for who, u in (("kid", kid), ("sso", sso)):
            w.heads[who] = {"Cookie": f"{settings.auth_cookie_name}={authn.issue_web_token(u)}"}
        assert kid.traveler_id is None
    page = w.client.get("/account/sharing", headers=w.heads["sso"]).text
    assert 'name="household_manager"' in page
    r = w.client.post("/account/sharing", headers=w.heads["sso"], data={
        "choice": "private", "new_traveler": f"Leo {w.tag}", "household_manager": w.name("ben")})
    assert r.status_code == 200 and "You asked the people" in r.text
    for who, tid in (("kid", mia), ("sso", leo)):
        assert not _err(w.post("ana", f"people/{tid}/login/{w.ids[who]}/approve"))
        with SessionLocal() as s:
            u = s.get(m.User, w.ids[who])
            assert (u.traveler_id, u.link_requested_at) == (tid, None)


# ------------------------------------------------------------------ a trip that waits
def test_a_login_opens_the_approvers_trips_and_the_rest_wait(w):
    mia = person(w)
    fill(w, mia)
    ours = trip(w, "ana", mia, w.travellers["ben"])
    bens = trip(w, "ben", mia, name="Dunes")                  # the same household's
    theirs = trip(w, "cam", mia, w.travellers["cam"], name="Coast")
    nobodys = trip(w, None, mia, name="Loose")
    child_login(w, mia)
    child = row(mia)
    assert (child.owner_id, child.household_id) == (w.ids["sam"], None)
    assert w.role("sam") is None                              # that takes their own yes
    # Theirs from here: neither parent can open or change it.
    assert fill(w, mia) == fill(w, mia, by="ben") == [404] * 4
    assert allergies(mia) == "hazelnut" and "Mia" not in w.page("ana")
    assert sees(w, "sam", ours) and not any(sees(w, "sam", t) for t in (bens, theirs, nobodys))

    # Everything that reads the roster as accounts still says "a guest" on Cam's.
    with SessionLocal() as s:
        sam, cams = s.get(m.User, w.ids["sam"]), s.get(m.Trip, theirs)
        assert [t.id for t in s.query(m.Trip).filter(scope.trip_filter(s, sam))] == [ours]
        assert scope.trip_role(s, sam, cams) is None and not scope.can_edit_trip(s, sam, cams)
        assert sam.id not in trip_sharing.on_trip_ids(s, cams)
        assert sam.id not in {getattr(u, "id", u) for u in account_purge.accounts_on(
            s, cams, leaver_id=w.ids["cam"])}
        assert who_svc.with_login(s, [mia], theirs) == set()
        assert [t.has_account for t in api_v1._roster_travelers(s, theirs) if t.id == mia] == [False]
        assert not s.query(m.User).filter(scope.known_account_filter(s, s.get(
            m.User, w.ids["cam"])), m.User.id == sam.id).count()
        assert ours in str(archive.sections(s, sam)[0]) and theirs not in str(
            archive.sections(s, sam)[0])
        assert not [x for x in crossed.find(s)["named"] if x[0] == theirs]
    assert w.client.get(f"/api/v1/trips/{theirs}", headers=bearer(w, "sam")).status_code == 404

    # Cam is asked, and Cam alone.
    page = w.client.get(f"/trips/{theirs}", headers=w.heads["cam"]).text
    assert "has a Run·dere login now" in page and w.name("sam") in page
    let_in = f"/trips/{theirs}/travelers/{mia}/let-in"
    for who in ("sam", "ana", "ada"):
        assert w.client.post(let_in, headers=w.heads[who], data={"user_id": w.ids["sam"]}
                             ).status_code == 404
    # Not for an account other than the one shown.
    w.client.post(let_in, headers=w.heads["cam"], data={"user_id": w.ids["ana"]})
    assert not sees(w, "sam", theirs)
    r = w.client.post(let_in, headers=w.heads["cam"], data={"user_id": w.ids["sam"]})
    assert r.status_code == 200 and "has a Run·dere login now" not in r.text
    assert sees(w, "sam", theirs) and not sees(w, "sam", nobodys)


def test_another_traveller_isnt_told_and_cant_agree(w):
    mia = person(w)
    theirs = trip(w, "cam", mia, w.travellers["cam"], w.travellers["ben"])
    child_login(w, mia)
    assert "has a Run·dere login now" not in w.client.get(
        f"/trips/{theirs}", headers=w.heads["ben"]).text
    assert w.client.post(f"/trips/{theirs}/travelers/{mia}/let-in", headers=w.heads["ben"],
                         data={"user_id": w.ids["sam"]}).status_code == 403
    assert not sees(w, "sam", theirs)


def test_a_booking_or_a_new_trip_doesnt_answer_for_the_owner(w):
    """Cam still knows them only as a name, so they join Cam's next trip as one."""
    mia = person(w)
    trip(w, "cam", mia, w.travellers["cam"])
    child_login(w, mia)
    new, mine = trip(w, "cam", name="Coast"), trip(w, "ana", name="Hills")
    with SessionLocal() as s:
        for t in (new, mine):
            who_svc.add_to_roster(s, t, s.get(m.TravelerIdentity, mia))
        s.commit()
    assert not sees(w, "sam", new) and sees(w, "sam", mine)


def test_nor_on_the_trip_of_someone_who_only_travels_with_them(w):
    """Ada (no admin here) is on Cam's trip with Mia, where Mia is still a guest."""
    mia = person(w)
    with SessionLocal() as s:
        dan = m.TravelerIdentity(display_name=f"Dan {w.tag}", kind="guest", owner_id=w.ids["ada"])
        s.add(dan)
        s.flush()
        s.get(m.User, w.ids["ada"]).traveler_id = dan = dan.id
        s.get(m.User, w.ids["ada"]).is_admin = False
        s.commit()
    coast = trip(w, "cam", mia, w.travellers["cam"], dan)
    child_login(w, mia)

    def joins():
        new = trip(w, "ada", dan, name="Moor")
        with SessionLocal() as s:
            who_svc.add_to_roster(s, new, s.get(m.TravelerIdentity, mia))
            s.commit()
        return new

    def let_in(t, by):
        w.client.post(f"/trips/{t}/travelers/{mia}/let-in", headers=w.heads[by],
                      data={"user_id": w.ids["sam"]})
    first = joins()
    let_in(coast, "cam")
    assert not sees(w, "sam", first) and not sees(w, "sam", joins())    # Cam's yes isn't Ada's
    with SessionLocal() as s:
        for (t,) in s.query(m.Trip.id).filter(m.Trip.owner_id == w.ids["ada"]).all():
            let_in(t, "ada")
    assert sees(w, "sam", joins())


def test_deleting_the_childs_account_leaves_a_guest_nobody_is_asked_about(w):
    mia = person(w)
    theirs = trip(w, "cam", mia, w.travellers["cam"])
    child_login(w, mia)
    _purge(w, "sam")
    with SessionLocal() as s:
        assert s.get(m.TripTraveler, (theirs, mia)).awaiting_owner is False
    assert row(mia).nationality is None


# ------------------------------------------------------------------ archive, API, demo
def test_a_managers_archive_holds_them_in_full(w):
    mia = person(w)
    fill(w, mia, by="ben")
    w.join("sam")
    for who in ("ana", "ben"):
        (one,) = w.asks(archive.people_section, who=who)["people"]
        assert one["name"] == f"Mia {w.tag}" and one["in_household"] is True
        assert one["homes"][0]["iata"] == "YYZ" and one["nationality"] == "CA"
        assert one["discovery"]["values"]["food"]["allergies"] == "hazelnut" and one["packing"]
    for who in ("sam", "cam", "ada"):
        assert w.asks(archive.people_section, who=who) == {"people": []}
    w.post("ana", "step-down")                                # a member: names only
    assert w.asks(archive.people_section, who="ana") == {"people": []}
    w.post("ben", f"people/{mia}/hand-back")
    assert w.asks(archive.people_section, who="ana")["people"][0]["in_household"] is False


def test_the_api_does_the_same(w):
    ana, call = bearer(w, "ana"), w.client.request
    r = call("POST", API, headers=ana, json={"name": f"Mia {w.tag}"})
    assert r.status_code == 200
    mia = r.json()["people"][0]["id"]
    assert call("POST", API, headers=ana, json={"name": f"Mia {w.tag}"}).status_code == 409
    for bad in ({}, {"name": "x", "traveler_id": mia}):
        assert call("POST", API, headers=ana, json=bad).status_code == 422
    assert call("PATCH", f"{API}/{mia}", headers=ana, json={"name": f"Mimi {w.tag}"}
                ).json()["people"] == [{"id": mia, "name": f"Mimi {w.tag}"}]
    r = call("PATCH", f"{DP}?for={mia}", headers=ana, json={"food": {"allergies": "hazelnut"}})
    assert r.status_code == 200 and allergies(mia) == "hazelnut"
    assert "hazelnut" in call("GET", f"{DP}?for={mia}", headers=bearer(w, "ben")).text
    r = call("PUT", f"{PP}?for={mia}", headers=ana, json={"questionnaire": {
        "style": "neutral", "footwear": "varied", "bags": {}}})
    assert r.status_code == 200 and r.json()["inventory_added"] == 0
    assert r.json()["counts"] == {"inventory": 0, "templates": 0, "bags": 0}
    assert stored(w.travellers["ana"]) == [0, 0, 0]           # not her own
    r = call("POST", f"{API}/{mia}/hand-back", headers=ana)
    assert r.json()["people"] == [] and r.json()["can_bring"] == [
        {"id": mia, "name": f"Mimi {w.tag}"}]
    call("POST", API, headers=ana, json={"traveler_id": mia})
    assert call("DELETE", f"{API}/{mia}", headers=ana).json()["people"] == []
    assert row(mia) is None


def test_closed_on_a_demo_server(w, monkeypatch):
    mia = person(w)
    monkeypatch.setattr(settings, "demo_mode", True)
    assert w.post("ana", "people", name="New").status_code == 403
    assert fill(w, mia) == [403] * 4
    assert w.client.post(API, headers=bearer(w, "ana"), json={"name": "New"}).status_code == 403
    page = w.page("ana")
    assert f"Mia {w.tag}" in page and f"people/{mia}/remove" not in page
    assert households_people(w) == [mia]


# ------------------------------------------------------------------ whose the waiting is
def waits(t, tid):
    with SessionLocal() as s:
        return s.get(m.TripTraveler, (t, tid)).awaiting_owner


def let_in(w, t, tid, by="cam", who="sam"):
    return w.client.post(f"/trips/{t}/travelers/{tid}/let-in", headers=w.heads[by],
                         data={"user_id": w.ids[who]})


def test_taking_them_off_and_adding_them_again_still_waits(w):
    mia = person(w)
    theirs = trip(w, "cam", mia, w.travellers["ana"])
    trip(w, "ana", mia)
    child_login(w, mia)
    # Ana linked the account and travels on Cam's trip: she can't open it for them.
    w.client.post(f"/trips/{theirs}/travelers/{mia}/remove", headers=w.heads["ana"])
    w.client.post(f"/trips/{theirs}/travelers", headers=w.heads["ana"], data={"traveler_id": mia})
    assert waits(theirs, mia) and not sees(w, "sam", theirs)
    other = trip(w, "cam", w.travellers["ana"], name="Hills")
    w.client.post(f"/trips/{other}/travelers", headers=w.heads["ana"], data={"traveler_id": mia})
    assert waits(other, mia)
    for t in (theirs, other):
        let_in(w, t, mia)
    third = trip(w, "cam", name="Moor")
    w.client.post(f"/trips/{third}/travelers", headers=w.heads["cam"], data={"traveler_id": mia})
    assert sees(w, "sam", theirs) and sees(w, "sam", third)


def test_off_the_only_trip_and_back_opens_nothing(w):
    """With no trip left on which Ana sees Mia, there is nobody for her to add."""
    mia = person(w)
    theirs = trip(w, "cam", mia, w.travellers["ana"])
    child_login(w, mia)
    w.client.post(f"/trips/{theirs}/travelers/{mia}/remove", headers=w.heads["ana"])
    w.client.post(f"/trips/{theirs}/travelers", headers=w.heads["ana"], data={"traveler_id": mia})
    assert not sees(w, "sam", theirs)
    with SessionLocal() as s:
        assert s.get(m.TripTraveler, (theirs, mia)) is None
        who_svc.add_to_roster(s, theirs, s.get(m.TravelerIdentity, mia))    # as a booking would
        s.commit()
    assert waits(theirs, mia) and not sees(w, "sam", theirs)


def test_a_deleted_trip_and_a_new_owner_keep_the_answer_open(w):
    """Cam deletes the trip Mia waited on; later Cam's account goes, and Ada gets
    the trip that is left."""
    mia = person(w)
    gone = trip(w, "cam", mia, w.travellers["cam"])
    child_login(w, mia)
    left = trip(w, "cam", w.travellers["cam"], name="Hills")
    with SessionLocal() as s:
        s.add(m.TripMember(trip_id=left, user_id=w.ids["ada"]))
        s.commit()
    assert w.client.delete(f"/api/v1/trips/{gone}", headers=bearer(w, "cam")).status_code == 204
    _purge(w, "cam")
    with SessionLocal() as s:
        assert s.get(m.Trip, left).owner_id == w.ids["ada"]
        assert [r.owner_id for r in s.query(m.RosterWait).filter_by(traveler_id=mia)] == [
            w.ids["ada"]]
        who_svc.add_to_roster(s, left, s.get(m.TravelerIdentity, mia))
        s.commit()
    assert waits(left, mia)
    _purge(w, "sam")                                 # no account left to agree to
    with SessionLocal() as s:
        assert s.query(m.RosterWait).filter_by(traveler_id=mia).count() == 0


def test_a_trip_without_an_owner_keeps_the_answer_open_too(w):
    """An admin decides there. Taken off and added again, Mia still waits, and also
    once the trip gets an owner."""
    mia = person(w)
    open_trip, second = trip(w, None, mia, w.travellers["ana"]), trip(w, None, name="Hills")
    trip(w, "ana", mia)
    child_login(w, mia)
    w.client.post(f"/trips/{open_trip}/travelers/{mia}/remove", headers=w.heads["ana"])
    w.client.post(f"/trips/{open_trip}/travelers", headers=w.heads["ana"],
                  data={"traveler_id": mia})
    assert waits(open_trip, mia) and not sees(w, "sam", open_trip)
    w.client.post(f"/trips/{open_trip}/travelers/{mia}/remove", headers=w.heads["ana"])
    r = w.client.put(f"/api/v1/trips/{second}/owner", headers=bearer(w, "ada"),
                     json={"user_id": w.ids["cam"]})
    assert r.status_code == 200, r.text
    for t in (open_trip, second):
        with SessionLocal() as s:
            who_svc.add_to_roster(s, t, s.get(m.TravelerIdentity, mia))
            s.commit()
        assert waits(t, mia) and not sees(w, "sam", t)
    let_in(w, open_trip, mia, by="ada")
    assert sees(w, "sam", open_trip) and not sees(w, "sam", second)


def test_an_add_cant_slip_past_an_approval(w, monkeypatch):
    """Cam adds Mia to a second trip; before that is saved, Ana links the account."""
    mia = person(w)
    trip(w, "cam", mia, w.travellers["ana"])
    second = trip(w, "cam", name="Hills")
    ask_for(w, "sam", f"Mia {w.tag}")
    looked, real = threading.Event(), who_svc.waits_for

    def look(*args):
        out = real(*args)
        looked.set()
        time.sleep(.6)                               # long enough for the approval to finish
        return out
    monkeypatch.setattr(who_svc, "waits_for", look)

    def add(s):
        who_svc.add_to_roster(s, second, s.get(m.TravelerIdentity, mia))
        s.commit()

    def approve(s):
        assert looked.wait(5)
        households.approve_link(s, SimpleNamespace(id=w.ids["ana"], passed_second_step=False), mia, w.ids["sam"])
    assert _at_once(add, approve) == [None, None]
    assert waits(second, mia) and not sees(w, "sam", second)


def test_they_are_a_guest_in_every_list_of_the_owners(w):
    from app.review import routes as review
    mia = person(w)
    theirs = trip(w, "cam", mia, w.travellers["ana"])
    other = trip(w, "cam", w.travellers["ana"], name="Hills")
    child_login(w, mia)

    def marks(t, who):
        out = w.client.get(f"/api/v1/trips/{t}/travelers", headers=bearer(w, who)).json()
        return [p["has_account"] for part in out.values() for p in part if p["id"] == mia]

    def who_flew(trip_id=None):
        with SessionLocal() as s:
            item = m.TravelItem(owner_id=w.ids["cam"], trip_id=trip_id, review={})
            out = review._passenger_context(
                s, {"item_type": "flight", "travelers": []}, w.travellers["cam"], w.ids["cam"],
                item, w.ids["cam"])
            return [p["has_account"] for p in out["identities"] if int(p["id"]) == mia]
    assert marks(theirs, "cam") == marks(other, "cam") == marks(other, "ana") == [False]
    assert who_flew() == who_flew(theirs) == who_flew(other) == [False]
    let_in(w, theirs, mia)
    assert marks(theirs, "cam") == marks(other, "cam") == who_flew(other) == [True]


def test_their_preferences_count_once_let_in_and_asked(w):
    """D-289, on a trip that waits: what the manager entered and what they say
    themself count for nothing, and there is nothing to answer yet."""
    from app.trips import trip_preferences
    from discover.resolvers.food import FoodResolver
    mia = person(w)
    fill(w, mia, tag="hazelnut")
    theirs, ours = trip(w, "cam", mia, w.travellers["cam"]), trip(w, "ana", mia, name="Hills")
    sam = bearer(w, "sam")

    def prompt():
        """What an AI is told on a Discover run of Cam's."""
        with SessionLocal() as s:
            profile = trip_preferences.discover_profile(
                s, s.get(m.Trip, theirs), s.get(m.User, w.ids["cam"]), None)
        place = SimpleNamespace(label="Lisbon")
        return FoodResolver._prompt(None, place, profile, [])

    def read(who="cam"):
        return (w.client.get(f"/api/v1/trips/{theirs}", headers=bearer(w, who)).text
                + w.client.get(f"/trips/{theirs}", headers=w.heads[who]).text + prompt())
    assert "hazelnut" in read() and "hazelnut" in prompt()     # entered for a guest: counted
    child_login(w, mia)
    # Theirs now, and still there for them.
    assert w.client.get(f"{DP}/editor", headers=sam).json()["values"]["food"][
        "allergies"] == "hazelnut"
    assert row(mia).profile_user_id == w.ids["sam"]
    w.client.patch(DP, headers=sam, json={"food": {"allergies": "hazelnut, sesame"}})
    assert "hazelnut" not in read() and "sesame" not in read()
    say = f"/api/v1/trips/{theirs}/my-preferences"
    assert w.client.put(say, headers=sam, json={"include": True}).status_code == 404
    with SessionLocal() as s:
        child = s.get(m.TravelerIdentity, mia)
        assert who_svc.my_answer(s, theirs, child) is None
        assert who_svc.unanswered_trips(s, child) == {ours}
        assert not who_svc.answer(s, theirs, s.get(m.User, w.ids["sam"]), True)
    let_in(w, theirs, mia)
    assert "sesame" not in read()
    assert w.client.put(say, headers=sam, json={"include": True}).status_code == 200
    assert "sesame" in prompt()


# ------------------------------------------------------------------ deleting, copying, admins
def test_a_child_isnt_deleted_with_somebody_elses_trips(w):
    """Ana takes Mia out of the household; then Ben, whose trip she is on, goes."""
    mia, mine = person(w), trip(w, "ben")
    fill(w, mia)
    with SessionLocal() as s:
        own = m.TravelerIdentity(display_name=f"Gran {w.tag}", kind="guest", owner_id=w.ids["ben"])
        s.add(own)
        s.flush()
        s.add_all([m.TripTraveler(trip_id=mine, traveler_id=t) for t in (mia, own.id)])
        s.commit()
        own = own.id
    w.post("ana", f"people/{mia}/hand-back")
    _purge(w, "ben")
    assert row(mia).owner_id == w.ids["ana"] and stored(mia) == [1, 1, 1]
    assert row(own) is None


@pytest.mark.parametrize("n", range(3))
def test_two_managers_accounts_deleted_at_once(w, n):
    mia = person(w)
    trip(w, "ana", mia, w.travellers["ben"])
    trip(w, "ben", mia, w.travellers["ana"], name="Hills")
    theirs = trip(w, "cam", mia, name="Moor")

    def purge(who):
        def go(s):
            account_purge.purge(s, w.ids[who])
            s.commit()
        return go
    assert _at_once(purge("ana"), purge("ben")) == [None, None]
    with SessionLocal() as s:
        alive = {u for (u,) in s.query(m.User.id)}
        assert not s.query(m.Trip).filter(m.Trip.owner_id.in_([w.ids["ana"], w.ids["ben"]])).count()
        assert s.get(m.TripTraveler, (theirs, mia)) is not None
    assert row(mia).owner_id == w.ids["cam"] and row(mia).owner_id in alive


def test_nobody_gets_the_words_of_an_account_unlinked_since(w):
    """An account was Mia's and its own preferences are still on her (D-289)."""
    mia = person(w)
    fill(w, mia)
    theirs = trip(w, "cam", mia)
    with SessionLocal() as s:
        s.get(m.TravelerIdentity, mia).profile_user_id = w.ids["sam"]
        s.get(m.TripTraveler, (theirs, mia)).prefs_no_at = accounts_routes._now()
        s.commit()
    assert "hazelnut" not in w.client.get(f"{DP}?for={mia}", headers=bearer(w, "ben")).text
    before = _all_travellers()
    w.post("ben", "leave", copies=[mia])
    (copy,) = _all_travellers() - before
    assert stored(copy) == [1, 1, 0] and row(copy).profile_user_id is None
    w.post("ana", f"people/{mia}/remove")
    with SessionLocal() as s:
        assert s.get(m.TripTraveler, (theirs, mia)).prefs_no_at is None
    assert row(mia).profile_user_id is None


def test_a_rename_tells_nothing_of_another_managers_names(w):
    mia = person(w)
    secret = f"Secret {w.tag}"
    with SessionLocal() as s:
        s.add(m.TravelerIdentity(display_name=secret, kind="guest", owner_id=w.ids["ana"]))
        s.commit()
    assert not _err(w.post("ben", f"people/{mia}/rename", name=secret))
    assert row(mia).display_name == secret
    w.post("ben", f"people/{mia}/rename", name=f"Mia {w.tag}")
    r = w.client.post(f"/trips/settings/travel-profile?for={mia}", headers=w.heads["ben"],
                      data={"display_name": secret.lower()})
    assert "is in use" not in r.text and row(mia).display_name == secret.lower()


def test_the_admin_pages_leave_them_out(w):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.admin import mount_admin
    from app.db import engine
    only_admin = FastAPI()                                      # the app mounts it at startup
    mount_admin(only_admin, engine)
    admin = TestClient(only_admin, follow_redirects=False)
    base, mia = "/admin/traveler-identity", person(w)
    fill(w, mia)
    out = person(w, "Leo")
    w.post("ana", f"people/{out}/hand-back")
    page = admin.get(f"{base}/list?pageSize=100").text
    assert f"Leo {w.tag}" in page and f"Mia {w.tag}" not in page
    for tid, there in ((out, 200), (mia, 404), (999999999, 404)):
        assert admin.get(f"{base}/details/{tid}").status_code == there
        assert admin.get(f"{base}/edit/{tid}").status_code == there
    data = {"display_name": f"Changed {w.tag}", "kind": "self", "generic": "y"}
    assert admin.post(f"{base}/edit/{mia}", data=data).status_code == 404
    admin.delete(f"{base}/delete?pks={mia}")
    kept = row(mia)
    assert (kept.display_name, kept.kind, kept.generic) == (f"Mia {w.tag}", "guest", False)
    assert stored(mia) == [1, 1, 1]
    # By id a wrong one and a household's read the same on the Users page.
    said = {w.client.post(f"/users/{w.ids['sam']}/traveler", headers=w.heads["ada"],
                          data={"traveler_id": tid}).headers["location"] for tid in (mia, 999999999)}
    assert len(said) == 1 and "err=" in said.pop()


def test_an_admins_link_loses_to_bringing_them_in(w):
    """The admin picked the traveller; Ana brings them in before it is saved."""
    with SessionLocal() as s:
        zed = m.TravelerIdentity(display_name=f"Zed {w.tag}", kind="guest", owner_id=w.ids["ana"])
        s.add(zed)
        s.commit()
        zed = zed.id
    with SessionLocal() as s:
        tid = authn.resolve_traveler(s, traveler_id=str(zed), new_name=None)
        s.rollback()
        with SessionLocal() as other:
            households.bring_in(other, SimpleNamespace(id=w.ids["ana"], passed_second_step=False), zed)
        with pytest.raises(authn.InHousehold):
            authn.link_traveller(s, s.get(m.User, w.ids["sam"]), tid)
        s.rollback()
        with pytest.raises(authn.InHousehold):
            authn.create_user(s, f"hh-late-{w.tag}", "Long-enough-pw-1", traveler_id=tid)
        s.rollback()
    assert households_people(w) == [zed]


def test_a_stale_save_says_so(w):
    mia = person(w)
    w.post("ana", "step-down")
    r = w.client.post(f"/trips/settings/discovery-profile?for={mia}", headers=w.heads["ana"],
                      data={"allergies": "sesame", "budget_ceiling": "0", "mobility": "no_limits"})
    assert r.status_code == 404 and "nothing was saved" in r.text and "Mia" not in r.text
    r = w.client.post(f"/review/home?for={mia}", data={"kind": "home_airport", "iata": "YYZ"},
                      headers={**w.heads["ana"], "HX-Request": "true"})
    assert r.status_code == 404
    page = w.client.get(r.headers["HX-Redirect"], headers=w.heads["ana"]).text
    assert "nothing was" in page and f"Mia {w.tag}" not in page
    assert stored(mia) == stored(w.travellers["ana"]) == [0, 0, 0]


# ------------------------------------------------------------------ every way of signing in
@pytest.mark.parametrize("kind", ["session", "personal", "oauth"])
def test_every_token_keeps_to_the_same_rules(w, kind):
    """The app's own token, a personal one, and a connected assistant's."""
    from app import oauth

    def token(who):
        with SessionLocal() as s:
            u = s.get(m.User, w.ids[who])
            if kind == "session":
                return bearer(w, who)
            if kind == "personal":
                return {"Authorization": f"Bearer {oauth.create_pat(s, u, 'test')[1]}"}
            app_, _ = oauth.register_client(s, name="Assistant", redirect_uris=[
                "https://assistant.example.com/cb"])
            grant = m.OAuthGrant(client_id=app_.id, user_id=u.id, token_version=u.token_version,
                                 expires_at=oauth._now() + oauth.timedelta(days=1))
            s.add(grant)
            s.commit()
            made.append((app_.id, grant.id))
            return {"Authorization": "Bearer " + oauth.issue_access(
                u, grant, "http://testserver/mcp")}
    made, call = [], w.client.request
    try:
        mia = person(w)
        fill(w, mia)
        theirs = trip(w, "cam", mia, w.travellers["cam"])
        ana, ada, sam, cam = (token(n) for n in ("ana", "ada", "sam", "cam"))
        got = call("GET", f"{DP}?for={mia}", headers=ana)
        assert got.status_code == 200 and "hazelnut" in got.text
        assert call("PATCH", f"{DP}?for={mia}", headers=ana,
                    json={"food": {"allergies": "sesame"}}).status_code == 200
        for other in (ada, cam, sam):
            assert call("GET", f"{DP}?for={mia}", headers=other).status_code == 404
            assert call("PATCH", f"{DP}?for={mia}", headers=other,
                        json={"notes": "x"}).status_code == 404
        child_login(w, mia)
        assert call("GET", f"{DP}?for={mia}", headers=ana).status_code == 404
        assert call("GET", f"/api/v1/trips/{theirs}", headers=sam).status_code == 404
        assert theirs not in call("GET", "/api/v1/trips", headers=sam).text
        listed = call("GET", f"/api/v1/trips/{theirs}/travelers", headers=cam).json()["travelers"]
        assert [p["has_account"] for p in listed if p["id"] == mia] == [False]
        if kind != "session":                         # /mcp takes the other two
            with w.client:                            # it runs with the app
                def tool(who, name, **args):
                    return w.client.post("/mcp", json={
                        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {"name": name, "arguments": args}}, headers={
                            **who, "Accept": "application/json, text/event-stream"}).json()["result"]
                assert tool(sam, "get_trip", trip_id=theirs)["isError"]
                assert theirs not in str(tool(sam, "list_trips"))
                assert "sesame" in str(tool(sam, "get_discovery_profile"))      # their own now
                trip_ = str(tool(cam, "get_trip", trip_id=theirs))
                assert f"Mia {w.tag}" in trip_ and "sesame" not in trip_
                assert w.name("sam") not in trip_
        let_in(w, theirs, mia)
        assert call("GET", f"/api/v1/trips/{theirs}", headers=sam).status_code == 200
    finally:
        with SessionLocal() as s:
            for app_id, grant_id in made:
                s.query(m.OAuthGrant).filter_by(id=grant_id).delete()
                s.query(m.OAuthClient).filter_by(id=app_id).delete()
            s.commit()


def test_support_access_opens_nothing_of_the_household(w):
    """Ana lets admins look: Ada reads her trips, not the people she looks after."""
    mia = person(w)
    fill(w, mia)
    ours, theirs = trip(w, "ana", mia), trip(w, "cam", mia)
    with SessionLocal() as s:
        for who in ("ana", "ben", "sam"):
            s.get(m.User, w.ids[who]).share_with_admins = True
        s.commit()
    ada = bearer(w, "ada")
    got = w.client.get(f"/api/v1/trips/{ours}", headers=ada)
    assert got.status_code == 200 and "hazelnut" not in got.text
    assert w.client.get(f"{DP}?for={mia}", headers=ada).status_code == 404
    assert fill(w, mia, by="ada", tag="sesame") == [404] * 4 and allergies(mia) == "hazelnut"
    ask_for(w, "sam", f"Mia {w.tag}")
    assert w.name("sam") not in w.client.get("/", headers=w.heads["ada"]).text
    w.post("ana", f"people/{mia}/login/{w.ids['sam']}/approve")
    # The child sharing with admins doesn't open a trip that waits.
    assert w.client.get(f"/api/v1/trips/{theirs}", headers=ada).status_code == 404


def test_a_trip_joined_elsewhere_neither_waits_nor_agrees(w):
    """SPEC-14 §6.1: its host put them on it, and only its joiner sees it here."""
    mia = person(w)
    theirs, joined = trip(w, "cam", mia), trip(w, "cam", mia, name="Joined")
    with SessionLocal() as s:
        s.get(m.Trip, joined).source = "linked"
        s.commit()
    child_login(w, mia, who="sam")
    with SessionLocal() as s:
        waits = {t.trip_id: t.awaiting_owner
                 for t in s.query(m.TripTraveler).filter_by(traveler_id=mia)}
        assert waits == {theirs: True, joined: False}
        # Somebody else's trip where Cam sees them still waiting, and the joined one
        # that doesn't: Cam hasn't agreed to anything.
        s.get(m.Trip, theirs).owner_id = w.ids["ada"]
        s.add(m.TripMember(trip_id=theirs, user_id=w.ids["cam"]))
        s.flush()
        assert who_svc.waits_for(s, w.ids["cam"], [mia]) == {mia}
        s.rollback()
    assert not sees(w, "sam", joined) and not sees(w, "sam", theirs)


def test_going_back_doesnt_open_the_trips_that_wait(tmp_path):
    """5.2 knows no waiting: on that version every row on a roster opens the trip."""
    url = f"sqlite:///{tmp_path / 'down.db'}"

    def alembic(*args):
        r = subprocess.run([sys.executable, "-m", "alembic", *args], cwd=ROOT, text=True,
                           env={**os.environ, "TX_DATABASE_URL": url}, capture_output=True)
        assert r.returncode == 0, r.stderr[-2000:]
    alembic("upgrade", "head")
    db = sa.create_engine(url)
    with db.begin() as c:
        c.execute(sa.text(
            "INSERT INTO traveler_identities (id, display_name, kind, owner_id, household_id) "
            "VALUES (1, 'Mia', 'guest', 'u', 'h'), (2, 'Mia', 'guest', 'u', NULL)"))
        c.execute(sa.text("INSERT INTO trip_travelers (trip_id, traveler_id, role, awaiting_owner) "
                          "VALUES ('t', 1, 'companion', 1), ('t', 2, 'companion', 0)"))
    alembic("downgrade", "0071")
    with db.begin() as c:
        assert c.execute(sa.text("SELECT traveler_id FROM trip_travelers")).fetchall() == [(2,)]
        # Names are unique per owner there.
        assert len({n for (n,) in c.execute(sa.text(
            "SELECT display_name FROM traveler_identities"))}) == 2
    alembic("upgrade", "head")
    db.dispose()
