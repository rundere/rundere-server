"""D-294: what a person with a login entered about themself is that account's. Once
an admin unlinks it, whoever looks after the traveller starts with empty pages that
say why; the same account finds everything again and no other does. And a linked
account owns its traveller (D-265). All data is invented."""
import asyncio
import itertools
import json
import os
import random
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import sqlalchemy as sa
from jinja2 import Environment
from sqlalchemy.orm import sessionmaker

pytest.importorskip("fastapi")
jsonschema = pytest.importorskip("jsonschema")
ROOT = Path(__file__).resolve().parent.parent
TRAVELLER = json.loads((ROOT / "schemas/archive/v1/traveller.schema.json").read_text())
sys.path.insert(0, str(ROOT))

from app import account_purge, archive, authn, clock, expenses, households, integrations  # noqa: E402
from app import models as m  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import SessionLocal, engine  # noqa: E402
from app.resolving import (OWNER_HOMES, load_home_profiles, load_homes_for_user,  # noqa: E402
                           load_identities)
from app.trips import who  # noqa: E402

from tests.test_preferences_consent import _link  # noqa: E402
from tests.test_preferences_consent import w as _consent_world  # noqa: E402

PROFILES = (m.HomeProfile, m.PackingProfile, m.DiscoveryProfile)
MARKS = tuple(who.PARTS.values())
PP = "/api/v1/me/packing-profile"
PAGES = {"homes": "/review/home", "details": "/trips/settings/travel-profile",
         "packing": "/trips/settings/packing-profile",
         "preferences": "/trips/settings/discovery-profile"}
# What Ben enters on each page, and what gives it away.
BEN = {"homes": {"kind": "home_airport", "label": "zz-ben-house", "iata": "YYZ"},
       "details": {"nationality": "ca", "base_currency": "CAD", "timezone": "Asia/Tokyo",
                   "aliases": "Zz Benjamin", "notes": "zz-ben-note"},
       "packing": {"style": "neutral", "footwear": "varied", "packing_style": "one_bag"},
       "preferences": {"allergies": "zz-ben-nut"}}
HERS = {"homes": {"kind": "home_airport", "label": "zz-her-house", "iata": "LHR"},
        "details": {"nationality": "nz", "base_currency": "NZD", "notes": "zz-her-note"},
        "packing": {"style": "neutral", "footwear": "minimal"},
        "preferences": {"allergies": "zz-her-nut"}}


def _nothing_left_over(s, new_ids):
    """SQLite gives a deleted traveller's id out again, and other tests leave rows that
    name one, on trips that are gone. Someone just made is on no trip."""
    for column in (m.TripTraveler.traveler_id, m.TripActivityTraveler.traveler_id,
                   m.TripExpense.payer_id, m.TripExpenseShare.traveler_id,
                   m.TripBudgetTraveler.traveler_id):
        s.query(column.class_).filter(column.in_(list(new_ids))).delete(
            synchronize_session=False)


@pytest.fixture
def w(_consent_world):
    world = _consent_world
    with SessionLocal() as s:
        _nothing_left_over(s, world.tid.values())
        s.commit()
    for part in PAGES:
        save(world, "ben", part, BEN[part])
    yield world
    with SessionLocal() as s:
        mine = [t for (t,) in s.query(m.TravelerIdentity.id).filter(sa.or_(
            m.TravelerIdentity.id.in_(world.tid.values()),
            m.TravelerIdentity.display_name.contains(world.tag)))]
        for M in PROFILES:
            s.query(M).filter(M.traveler_id.in_(mine)).delete(synchronize_session=False)
        s.query(m.TravelerIdentity).filter(m.TravelerIdentity.id.in_(mine)).delete(
            synchronize_session=False)
        s.commit()


def url(w, part, other=None):
    return PAGES[part] + (f"?for={w.tid[other]}" if other else "")


def save(w, n, part, data, other=None):
    r = w.client.post(url(w, part, other), headers=w.web[n], data=data)
    assert r.status_code in (200, 303), r.text
    return r


def page(w, n, part, other=None):
    r = w.client.get(url(w, part, other), headers=w.web[n])
    assert r.status_code == 200, r.text
    return r.text


def ident(w, n="ben"):
    with SessionLocal() as s:
        t = s.get(m.TravelerIdentity, w.tid[n])
        if t is not None:
            s.expunge(t)
        return t


def rows(w, n="ben"):
    with SessionLocal() as s:
        return [s.query(M).filter_by(traveler_id=w.tid[n]).count() for M in PROFILES]


def entered(w, n, other=None):
    """Which parts of Ben's words `n` sees: on the pages, and in the app's API."""
    who_for = f"?for={w.tid[other]}" if other else ""
    api = w.client.get(PP + who_for, headers=w.api[n]).json()
    d = page(w, n, "details", other)
    return {"homes": "zz-ben-house" in page(w, n, "homes", other),
            "details": any(x in d for x in ("zz-ben-note", "Zz Benjamin", 'value="CA" selected',
                                            'value="CAD" selected')),
            "packing": (api["questionnaire"]["footwear"] == "varied"
                        or api["preferences"]["packing_style"] == "one_bag"),
            "preferences": "zz-ben-nut" in page(w, n, "preferences", other)}


ALL, NONE = dict.fromkeys(PAGES, True), dict.fromkeys(PAGES, False)


def test_whoever_looks_after_them_starts_empty_and_only_the_same_account_gets_it_back(w):
    assert entered(w, "ben") == ALL
    assert all("Another account" not in page(w, "ben", p) for p in PAGES)
    _link(w, "ben", "none")
    assert entered(w, "ada", "ben") == NONE
    for part in PAGES:
        text = page(w, "ada", part, "ben")
        assert "Another account kept the" in text and "Saving replaces it" in text, part
    assert w.name("ben") in page(w, "ada", "details", "ben")          # the name stays
    # Another account linked there gets none of it either, and is told.
    _link(w, "cam", "none")
    _link(w, "cam", w.tid["ben"])
    assert entered(w, "cam") == NONE
    assert all("Another account kept the" in page(w, "cam", p) for p in PAGES)
    assert "Another account" in w.client.get(PP, headers=w.api["cam"]).json()["notice"]
    # The same account finds all of it.
    _link(w, "cam", "none")
    _link(w, "ben", w.tid["ben"])
    assert entered(w, "ben") == ALL and rows(w) == [1, 1, 1]
    assert w.client.get(PP, headers=w.api["ben"]).json()["notice"] is None


@pytest.mark.parametrize("part", PAGES)
def test_saving_one_page_replaces_that_page_and_uncovers_nothing_else(w, part):
    _link(w, "ben", "none")
    save(w, "ada", part, HERS[part], "ben")
    assert entered(w, "ada", "ben") == NONE
    assert "Another account" not in page(w, "ada", part, "ben")
    assert all("Another account" in page(w, "ada", p, "ben") for p in PAGES if p != part)
    t = ident(w)
    assert [p for p, c in who.PARTS.items() if getattr(t, c) is None] == [part]
    if part == "details":                                   # nothing of his is left under hers
        assert (t.nationality, t.notes, t.timezone, t.aliases) == ("NZ", "zz-her-note", None, [])
    # Linked again he has the other three, and hers is his now, as on any linking.
    _link(w, "ben", w.tid["ben"])
    assert entered(w, "ben") == {**ALL, part: False}
    assert "Another account" not in page(w, "ben", part)


def test_a_hidden_home_cant_be_opened_changed_or_deleted_by_its_number(w):
    with SessionLocal() as s:
        hid = s.query(m.HomeProfile).filter_by(traveler_id=w.tid["ben"]).one().id
    _link(w, "ben", "none")
    h, q = {"headers": w.web["ada"]}, f"for={w.tid['ben']}"
    assert "zz-ben-house" not in w.client.get(f"/review/home?{q}&edit={hid}", **h).text
    w.client.post(f"/review/home/delete/{hid}?{q}", **h)
    # A save that is refused replaces nothing.
    w.client.post(f"/review/home?{q}", **h, data={"kind": "home_airport", "label": "x", "iata": "?"})
    assert rows(w)[0] == 1
    w.client.post(f"/review/home?{q}", **h, data={**HERS["homes"], "edit_id": str(hid)})
    with SessionLocal() as s:
        assert [x.label for x in s.query(m.HomeProfile).filter_by(
            traveler_id=w.tid["ben"])] == ["zz-her-house"]


def test_a_hidden_nationality_cant_be_guessed(w):
    """A code no longer in the list is accepted only when it is the one stored."""
    with SessionLocal() as s:
        s.get(m.TravelerIdentity, w.tid["ben"]).nationality = "ZQ"
        s.commit()
    _link(w, "ben", "none")
    save(w, "ada", "details", {"nationality": "ZQ"}, "ben")
    assert ident(w).nationality is None


def test_the_app_changing_one_packing_preference_starts_from_blank(w):
    _link(w, "ben", "none")
    q = f"{PP}?for={w.tid['ben']}"
    r = w.client.patch(q, headers=w.api["ada"], json={"laundry_comfort": "machine"})
    assert r.status_code == 200, r.text
    got = r.json()
    assert not got["answered"] and got["notice"] is None
    assert got["preferences"]["packing_style"] != "one_bag"


def test_every_other_reader(w, monkeypatch):
    """What uses them without a page: homes for research and packing, their clock,
    currency and AirTrail id, the trip page's nationality, and the archive."""
    from app.trips import discovery_jobs
    from planning.runner import load_profile, profile_ready
    runs = []
    monkeypatch.setattr(discovery_jobs, "launch", lambda trip_id, **kw: runs.append(kw) or "r")
    trip = w.new_trip("ben", owner="ada")
    with SessionLocal() as s:
        s.get(m.TravelerIdentity, w.tid["ben"]).airtrail_user_id = "zz-ben-airtrail"
        s.commit()

    def used(n):
        runs.clear()
        w.client.post(f"/trips/{trip}/discover", headers=w.web[n])
        with SessionLocal() as s:
            u = s.get(m.User, w.uid[n])
            tid = u.traveler_id
            kept = json.dumps([archive.traveller_section(s, u), archive.packing_section(s, u),
                               archive.discovery_section(s, u)], default=str)
            return {
                "homes": bool(load_homes_for_user(s, u.id)),
                "answered": profile_ready(s, tid, owner=False, account=u.id),
                "packing": load_profile(s, tid, owner=False,
                                        account=u.id)["packing_style"] == "one_bag",
                "clock": str(clock.zone_for(s, u)) == "Asia/Tokyo",
                "currency": expenses.own_currency(s, u) == "CAD",
                "airtrail": integrations._traveller_airtrail_id(s, u) is not None,
                "me": "CAD" in w.client.get("/api/v1/auth/me", headers=w.api[n]).text,
                "run": any(r["nationality"] == "CA" for r in runs),
                "run homes": any(r["home_profiles"] for r in runs),
                "run currency": any("CAD" in r["base_currencies"] for r in runs),
                **{f"archive {x}": x in kept for x in (
                    "zz-ben-house", "zz-ben-note", "Zz Benjamin", "zz-ben-nut", "one_bag",
                    "CAD")}}
    mine = used("ben")
    assert all(mine.values()), mine                         # the test reads every place
    nat = 'title="Nationality">CA<'
    assert nat in w.client.get(f"/trips/{trip}", headers=w.web["ada"]).text     # D-199
    _link(w, "ben", "none")
    assert nat not in w.client.get(f"/trips/{trip}", headers=w.web["ada"]).text
    with SessionLocal() as s:
        assert load_home_profiles(s, w.tid["ben"]) == []
        # Bookings in his other name still find him; nobody is shown it.
        known = next(i for i in load_identities(s) if i.id == str(w.tid["ben"]))
        assert known.aliases == ("Zz Benjamin",)
    _link(w, "cam", "none")
    _link(w, "cam", w.tid["ben"])
    theirs = used("cam")
    assert not any(theirs.values()), theirs


def test_picking_bags_still_knows_a_linked_persons_one_bag_rule(w):
    from planning.runner import reassign_bags
    trip = w.new_trip(owner="ben")
    with SessionLocal() as s:
        plan = m.PackingPlan(trip_id=trip, user_id=w.uid["ben"])
        line = m.PackingItem(trip_id=trip, user_id=w.uid["ben"], item_key="zz:thing",
                             label="Zz thing", category="clothing", bag="checked")
        s.add_all([plan, line])
        s.flush()
        reassign_bags(s, plan, w.uid["ben"], w.tid["ben"])
        assert line.bag == "carry_on"
        s.rollback()


def test_the_servers_own_traveller(w, monkeypatch):
    """`self`: rows from before 4.1 name nobody and are read as theirs."""
    with SessionLocal() as s:
        others = [x.id for x in s.query(m.TravelerIdentity).filter_by(kind="self")]
        s.query(m.TravelerIdentity).filter_by(kind="self").update({"kind": "guest"})
        s.get(m.TravelerIdentity, w.tid["ben"]).kind = "self"
        old = m.HomeProfile(kind="base", label="zz-ben-old", lat=1.0, lon=1.0, radius_km=50)
        s.add(old)
        s.commit()
        oid = old.id
    try:
        def labels(**kw):
            with SessionLocal() as s:
                return {h.label for h in load_home_profiles(s, **kw)}
        both = {"zz-ben-house", "zz-ben-old"}
        assert both <= labels(who=OWNER_HOMES)
        _link(w, "ben", "none")
        assert labels(who=OWNER_HOMES) == labels(who=w.tid["ben"]) == set()
        with SessionLocal() as s:
            assert integrations._self_airtrail_id(s) is None
        monkeypatch.setattr(settings, "auth_required", False)
        assert both <= labels(who=OWNER_HOMES)              # sign-in off: one person
        monkeypatch.setattr(settings, "auth_required", True)
        save(w, "ada", "homes", HERS["homes"], "ben")
        assert labels(who=OWNER_HOMES) == {"zz-her-house"}
    finally:
        with SessionLocal() as s:
            s.query(m.HomeProfile).filter_by(id=oid).delete()
            s.get(m.TravelerIdentity, w.tid["ben"]).kind = "guest"
            s.query(m.TravelerIdentity).filter(m.TravelerIdentity.id.in_(others)).update(
                {"kind": "self"}, synchronize_session=False)
            s.commit()


def test_a_household_copy_and_the_archive_leave_it_out(w):
    _link(w, "ben", "none")
    with SessionLocal() as s:
        t = s.get(m.TravelerIdentity, w.tid["ben"])
        t.owner_id = w.uid["ana"]                           # whoever may look after them
        s.commit()
        kept = json.dumps(archive.people_section(s, s.get(m.User, w.uid["ana"])), default=str)
        assert w.name("ben") in kept and "zz-ben" not in kept and "Zz Benjamin" not in kept
        households._copy(s, t, w.uid["cam"])
        copy = s.query(m.TravelerIdentity).filter_by(owner_id=w.uid["cam"],
                                                     display_name=w.name("ben")).one()
        assert all(getattr(copy, c) is None for c in MARKS)
        assert not any(getattr(copy, f) for f in who.DETAILS)
        assert not any(s.query(M).filter_by(traveler_id=copy.id).count() for M in PROFILES)
        s.rollback()


# ------------------------------------------------------------------ whose traveller it is
def test_a_linked_account_owns_its_traveller_while_it_is_linked(w):
    """Gran is Ana's guest. Linked she is her own; after that, the admins'."""
    _link(w, "cam", "none")
    _link(w, "cam", w.tid["gran"])
    assert ident(w, "gran").owner_id == w.uid["cam"]
    _link(w, "cam", "none")
    assert ident(w, "gran").owner_id is None
    for n, status in (("ada", 200), ("ana", 404), ("cam", 404)):
        r = w.client.get(f"{PP}?for={w.tid['gran']}", headers=w.api[n])
        assert r.status_code == status, n


def test_linking_someone_they_already_have_by_name(w):
    with SessionLocal() as s:
        s.add(m.TravelerIdentity(display_name=w.name("gran"), kind="guest",
                                 owner_id=w.uid["cam"]))
        s.commit()
    _link(w, "cam", "none")
    _link(w, "cam", w.tid["gran"])
    assert ident(w, "gran").display_name == f"{w.name('gran')} (2)"


@pytest.mark.parametrize("first", ["ana", "cam"])
def test_deleting_the_two_accounts_in_either_order(w, first):
    """Ana made Gran, who is on her trip and on Ada's, and Cam is Gran now. Ana's
    leaving hands Gran to no trip's owner; Cam's takes what Cam entered."""
    _link(w, "cam", "none")
    _link(w, "cam", w.tid["gran"])
    for part in PAGES:
        save(w, "cam", part, BEN[part])
    trip = w.new_trip("gran", owner="ada")
    w.new_trip("gran")

    def purge(n):
        with SessionLocal() as s:
            account_purge.purge(s, w.uid[n])
            s.commit()
    purge(first)
    if first == "ana":
        assert ident(w, "gran").owner_id == w.uid["cam"]
        assert entered(w, "cam") == ALL
        purge("cam")
    else:
        purge("ana")
    gran = ident(w, "gran")
    assert rows(w, "gran") == [0, 0, 0] and gran.display_name == w.name("gran")
    assert not any(getattr(gran, f) for f in (*who.DETAILS, *MARKS))
    assert gran.owner_id not in (w.uid["ana"], w.uid["cam"])
    with SessionLocal() as s:
        assert s.get(m.TripTraveler, (trip, w.tid["gran"])) is not None


def test_a_traveller_linked_before_the_upgrade_goes_to_its_account(w):
    """Its owner is still whoever made it, when that account is deleted."""
    with SessionLocal() as s:
        s.get(m.TravelerIdentity, w.tid["ben"]).owner_id = w.uid["ana"]
        s.commit()
    w.new_trip("ben", owner="ada")
    with SessionLocal() as s:
        account_purge.purge(s, w.uid["ana"])
        s.commit()
    assert ident(w).owner_id == w.uid["ben"] and entered(w, "ben") == ALL


def test_what_waits_for_an_account_outlives_the_travellers_owner(w):
    """An owner can still be recorded there from before 5.3."""
    _link(w, "ben", "none")
    save(w, "ada", "homes", HERS["homes"], "ben")
    with SessionLocal() as s:
        s.get(m.TravelerIdentity, w.tid["ben"]).owner_id = w.uid["ana"]
        s.commit()
        account_purge.purge(s, w.uid["ana"])
        s.commit()
    assert ident(w).owner_id is None and rows(w) == [0, 1, 1]
    _link(w, "ben", w.tid["ben"])
    assert entered(w, "ben") == {**ALL, "homes": False}


def test_a_households_manager_starts_empty_too(w):
    with SessionLocal() as s:
        home = m.Household(name=f"Ud {w.tag}")
        s.add(home)
        s.flush()
        s.add(m.HouseholdMember(household_id=home.id, user_id=w.uid["ana"], role="manager"))
        hid = home.id
        s.commit()
    try:
        _link(w, "ben", "none")
        with SessionLocal() as s:
            t = s.get(m.TravelerIdentity, w.tid["ben"])
            t.owner_id, t.household_id = w.uid["ana"], hid
            s.commit()
        assert entered(w, "ana", "ben") == NONE
        assert all("Another account kept the" in page(w, "ana", p, "ben") for p in PAGES)
    finally:
        with SessionLocal() as s:
            s.get(m.TravelerIdentity, w.tid["ben"]).household_id = None
            s.query(m.HouseholdMember).filter_by(household_id=hid).delete()
            s.query(m.Household).filter_by(id=hid).delete()
            s.commit()


@pytest.mark.parametrize("on_a_trip", [True, False])
def test_deleting_an_unlinked_account_takes_what_it_left(w, on_a_trip):
    if on_a_trip:
        w.new_trip("ben", owner="ada")
    _link(w, "ben", "none")
    save(w, "ada", "homes", HERS["homes"], "ben")
    with SessionLocal() as s:
        account_purge.purge(s, w.uid["ben"])
        s.commit()
    assert rows(w) == [1, 0, 0]                             # what Ada entered since stays
    t = ident(w)
    assert not any(getattr(t, f) for f in (*who.DETAILS, *MARKS))


def test_nobody_is_left_when_all_of_it_was_the_accounts(w):
    _link(w, "ben", "none")
    with SessionLocal() as s:
        account_purge.purge(s, w.uid["ben"])
        s.commit()
    assert ident(w) is None and rows(w) == [0, 0, 0]


def test_someone_elses_deletion_doesnt_take_what_waits_for_an_account(w):
    """Ben, unlinked, was on nothing but Ana's trip, which goes with her account."""
    w.new_trip("ben")
    _link(w, "ben", "none")
    with SessionLocal() as s:
        account_purge.purge(s, w.uid["ana"])
        s.commit()
    _link(w, "ben", w.tid["ben"])
    assert entered(w, "ben") == ALL


def test_deleting_a_traveller_on_the_admin_page_deletes_what_was_entered(w):
    """SQLite gives the number out again: the next traveller must not have it."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.admin import mount_admin
    from app.db import engine
    only_admin = FastAPI()                                  # the app mounts it at startup
    mount_admin(only_admin, engine)
    _link(w, "ben", "none")
    r = TestClient(only_admin, follow_redirects=False).delete(
        f"/admin/traveler-identity/delete?pks={w.tid['ben']}")
    assert r.status_code == 200, r.text
    assert ident(w) is None and rows(w) == [0, 0, 0]


def purge(w, n):
    with SessionLocal() as s:
        account_purge.purge(s, w.uid[n])
        s.commit()


@pytest.mark.parametrize("on_a_trip", [True, False])
def test_deleting_the_account_linked_since_leaves_the_first_ones(w, on_a_trip):
    """Ben, unlinked; Cam linked there, saves homes, says yes on a trip; Cam is deleted."""
    trip = w.new_trip("ben", owner="ada") if on_a_trip else None
    _link(w, "ben", "none")
    _link(w, "cam", "none")
    _link(w, "cam", w.tid["ben"])
    save(w, "cam", "homes", HERS["homes"])
    if trip:
        w.say("cam", "yes", trip)
    purge(w, "cam")
    t = ident(w)
    assert rows(w) == [0, 1, 1] and t.notes == "zz-ben-note" and t.owner_id is None
    assert entered(w, "ada", "ben") == NONE
    if trip:                                    # Cam's yes doesn't start to count Ben's words
        assert w.answer("ben", trip) is None
    _link(w, "ben", w.tid["ben"])
    assert entered(w, "ben") == {**ALL, "homes": False}


# The rule as a model, against the app: whose each part is, and what is in it.
class _History:
    """One traveller, some accounts that may be linked to it, and an admin."""

    def __init__(self, w, names, trip):
        self.w, self.names, self.log = w, names, []
        with SessionLocal() as s:
            t = m.TravelerIdentity(display_name=f"Ud history {w.tag}", kind="guest")
            s.add(t)
            s.flush()
            self.tid = w.tid["history"] = t.id
            _nothing_left_over(s, [t.id])
            if trip:
                s.add(m.TripTraveler(trip_id=trip, traveler_id=t.id))
            self.uid = {}
            for n in names:
                u = m.User(username=f"ud-{n}-{w.tag}-{t.id}", auth_source="local",
                           email=f"ud-{n}-{w.tag}-{t.id}@example.test")
                s.add(u)
                s.flush()
                self.uid[n] = w.uid[f"{n}{t.id}"] = u.id
                w.web[n] = {"Cookie": f"{settings.auth_cookie_name}={authn.issue_web_token(u)}"}
            s.commit()
        self.trip, self.on, self.alive, self.exists = trip, None, set(names), True
        self.mark, self.has = dict.fromkeys(PAGES), dict.fromkeys(PAGES)
        self.owner = None

    def ops(self):
        out = [("save", p) for p in PAGES]
        out += [("unlink", self.on)] if self.on else [("link", n) for n in sorted(self.alive)]
        return out + [("delete", n) for n in sorted(self.alive)]

    def do(self, op, arg):
        self.log.append((op, arg))
        if op == "save":
            # A home is added to the ones there; deleting what was theirs comes first.
            if arg == "homes":
                with SessionLocal() as s:
                    if self.mark[arg] == self.on:
                        s.query(m.HomeProfile).filter_by(traveler_id=self.tid).delete()
                        s.commit()
            say = f"zz{len(self.log)}"
            data = {"homes": {**HERS["homes"], "label": say}, "details": {"notes": say},
                    "packing": {**HERS["packing"], "clothing": "smart"},
                    "preferences": {"allergies": say}}[arg]
            save(self.w, self.on or "ada", arg, data, None if self.on else "history")
            self.mark[arg], self.has[arg] = self.on, "yes" if arg == "packing" else say
        elif op == "link":
            with SessionLocal() as s:
                authn.link_traveller(s, s.get(m.User, self.uid[arg]), self.tid)
                s.commit()
            self.on, self.owner = arg, self.uid[arg]
            self.mark = {p: v or arg for p, v in self.mark.items()}
        elif op == "unlink":
            with SessionLocal() as s:
                authn.link_traveller(s, s.get(m.User, self.uid[arg]), None)
                s.commit()
            self.on = self.owner = None
        else:
            was = self.on == arg or arg in self.mark.values()
            with SessionLocal() as s:
                account_purge.purge(s, self.uid[arg])
                s.commit()
            self.alive.remove(arg)
            left = self.on == arg
            self.on = None if left else self.on
            for p in PAGES:
                if self.mark[p] == arg:
                    self.mark[p], self.has[p] = self.on, None
            if left:            # a bare name is the trip owner's guest; else the admins'
                self.owner = (self.w.uid["ada"] if self.trip and not any(self.mark.values())
                              else None)
            self.exists = bool(not was or self.trip or self.on or any(self.mark.values())
                               or any(self.has.values()))

    def check(self):
        with SessionLocal() as s:
            t = s.get(m.TravelerIdentity, self.tid)
            assert (t is not None) == self.exists, self.log
            homes = [h.label for h in s.query(m.HomeProfile).filter_by(traveler_id=self.tid)]
            pack = s.query(m.PackingProfile).filter_by(traveler_id=self.tid).count()
            prefs = [p.values["food"]["allergies"] for p in
                     s.query(m.DiscoveryProfile).filter_by(traveler_id=self.tid)]
            one = lambda x: x[0] if x else None                          # noqa: E731
            assert max(len(homes), pack, len(prefs)) <= 1, self.log
            assert {"homes": one(homes), "packing": "yes" if pack else None,
                    "preferences": one(prefs), "details": t and t.notes} == self.has, self.log
            for n in self.alive:
                archived = archive.traveller_section(s, s.get(m.User, self.uid[n]))
                jsonschema.validate(json.loads(archive._dump(archived)), TRAVELLER)
            if t is not None:
                assert {p: getattr(t, c) for p, c in who.PARTS.items()} == {
                    p: self.uid.get(v) for p, v in self.mark.items()}, self.log
                assert t.owner_id == self.owner, self.log


def _histories(w):
    """Every order for two accounts, one part saved; then long ones for three."""
    kinds = [("link", 0), ("link", 1), ("unlink", None), ("save", "homes"),
             ("delete", 0), ("delete", 1)]
    for steps in itertools.product(kinds, repeat=5):
        yield ("kim", "lee"), steps
    for seed in range(40):
        yield ("kim", "lee", "max"), random.Random(seed)


@pytest.mark.parametrize("on_a_trip", [True, False])
def test_every_order_of_link_unlink_save_and_delete(w, on_a_trip):
    trip = w.new_trip(owner="ada") if on_a_trip else None
    seen, tags = set(), 0
    for names, steps in _histories(w):
        rnd = steps if isinstance(steps, random.Random) else None
        if rnd is None:
            # Only sequences where every step can happen, and one of two mirror images.
            on, alive, ok = None, {0, 1}, steps[0] == ("link", 0)
            for op, a in steps:
                ok = ok and {"link": on is None and a in alive, "unlink": on is not None,
                             "save": True, "delete": a in alive}[op]
                on = a if op == "link" else None if op == "unlink" or (
                    op == "delete" and on == a) else on
                alive = alive - {a} if op == "delete" else alive
            if not ok or steps in seen:
                continue
            seen.add(steps)
        h = _History(w, names, trip)
        tags += 1
        for i in range(12 if rnd else len(steps)):
            if rnd:
                op, arg = rnd.choice(h.ops())
            else:
                op, arg = steps[i]
                arg = h.on if op == "unlink" else names[arg] if isinstance(arg, int) else arg
            h.do(op, arg)
            h.check()
            if not h.exists:
                break
        with SessionLocal() as s:
            for M in PROFILES:
                s.query(M).filter_by(traveler_id=h.tid).delete()
            s.query(m.TripTraveler).filter_by(traveler_id=h.tid).delete()
            s.query(m.User).filter(m.User.id.in_(h.uid.values())).delete()
            s.query(m.TravelerIdentity).filter_by(id=h.tid).delete()
            s.commit()
    assert tags > 100


def test_a_link_made_while_the_account_is_deleted(w, monkeypatch):
    """Ben's account goes, and his old traveller with it, just as Cam is linked there:
    Cam gets the traveller or is refused, never one that isn't there."""
    _link(w, "ben", "none")
    _link(w, "cam", "none")
    real, out, threads = who.with_login, [], []

    def link():
        try:
            with SessionLocal() as s:
                authn.link_traveller(s, s.get(m.User, w.uid["cam"]), w.tid["ben"])
                s.commit()
        except authn.TravellerTaken as ex:
            out.append(ex)

    def after_the_look(session, ids, *a):
        found = real(session, ids, *a)
        if not threads:
            threads.append(threading.Thread(target=link))
            threads[0].start()
            threads[0].join(1)                  # it waits for the purge, or it is done
        return found
    monkeypatch.setattr(who, "with_login", after_the_look)
    purge(w, "ben")
    monkeypatch.setattr(who, "with_login", real)
    assert threads, "the purge asks who is linked"
    threads[0].join(30)
    assert len(out) == 1 and ident(w) is None
    with SessionLocal() as s:
        assert s.get(m.User, w.uid["cam"]).traveler_id is None


@pytest.mark.parametrize("first", ["purge", "link"])
def test_a_deletion_and_a_link_between_two_of_its_travellers(w, first):
    """The deletion changes a traveller Ben left things on and, as a guest of the trip
    he deletes, the one Cam is linked to; Cam is moved from the one to the other. Held
    in different orders, on Postgres each waits for the other and one is stopped."""
    with SessionLocal() as s:
        for n in ("low", "high"):
            t = m.TravelerIdentity(display_name=f"Ud {n} {w.tag}", kind="guest")
            s.add(t)
            s.flush()
            w.tid[n] = t.id
        _nothing_left_over(s, [w.tid["low"], w.tid["high"]])
        s.commit()
    for n, tid in (("cam", "low"), ("ben", "high")):
        _link(w, n, "none")
        _link(w, n, w.tid[tid])
    save(w, "ben", "homes", BEN["homes"])
    _link(w, "ben", "none")
    trip = w.new_trip("low", owner="ben")
    w.new_trip("high", owner="ana")                 # so that a name stays to be linked to
    two = {str(w.tid["low"]), str(w.tid["high"])}
    errors, holds = [], threading.Event()

    def work(name):
        try:
            if name == "purge":
                with SessionLocal() as s:
                    account_purge.purge(s, w.uid["ben"], choices={trip: {"action": "delete"}})
                    s.commit()
            else:
                with SessionLocal() as s:
                    authn.link_traveller(s, s.get(m.User, w.uid["cam"]), w.tid["high"])
                    s.commit()
        except Exception as ex:
            errors.append((name, repr(ex)[:300]))

    def pause(conn, cursor, statement, params, *a):
        """After the first of the two it holds, long enough for the other to start."""
        if (threading.current_thread().name == first and not holds.is_set()
                and statement.startswith("UPDATE traveler_identities SET kind")
                and two & {str(v) for v in
                           (params.values() if isinstance(params, dict) else params)}):
            holds.set()
            time.sleep(1)
    threads = {n: threading.Thread(target=work, args=(n,), name=n) for n in ("purge", "link")}
    sa.event.listen(engine, "after_cursor_execute", pause)
    try:
        threads.pop(first).start()
        assert holds.wait(20)
        for t in threads.values():
            t.start()
        for t in threading.enumerate():
            if t.name in ("purge", "link"):
                t.join(40)
    finally:
        sa.event.remove(engine, "after_cursor_execute", pause)
    assert errors == []
    with SessionLocal() as s:
        assert s.get(m.User, w.uid["ben"]) is None
        assert s.get(m.User, w.uid["cam"]).traveler_id == w.tid["high"]
        assert not s.query(m.HomeProfile).filter_by(traveler_id=w.tid["high"]).count()


def test_a_link_under_way_when_the_account_is_deleted(w):
    """The other order: the link comes first, and the deletion waits and sees it."""
    _link(w, "ben", "none")
    _link(w, "cam", "none")
    with SessionLocal() as first:
        authn.link_traveller(first, first.get(m.User, w.uid["cam"]), w.tid["ben"])
        first.flush()
        t = threading.Thread(target=purge, args=(w, "ben"))
        t.start()
        t.join(1)
        first.commit()
    t.join(30)
    assert ident(w).owner_id == w.uid["cam"] and rows(w) == [0, 0, 0]


@pytest.mark.parametrize("part", PAGES)
def test_a_persons_own_save_that_arrives_after_they_were_unlinked(w, monkeypatch, part):
    from app import acting
    real, once = acting.hold_own, [1]

    def late(session, user):
        if once and user.id == w.uid["ben"]:
            once.pop()
            session.commit()
            _link(w, "ben", "none")
            save(w, "ada", part, HERS[part], "ben")
        return real(session, user)
    monkeypatch.setattr(acting, "hold_own", late)
    r = w.client.post(PAGES[part], headers=w.web["ben"], data=BEN[part])
    assert not once and (r.status_code == 404 or "wasn" in r.text or "not saved" in r.text)
    assert entered(w, "ada", "ben") == NONE
    assert getattr(ident(w), who.PARTS[part]) is None and "Another account" not in page(
        w, "ada", part, "ben")


@pytest.mark.parametrize("call", ["patch " + PP, "patch /api/v1/me/discovery-profile"])
def test_so_does_one_from_the_app(w, monkeypatch, call):
    from app import acting
    real, once = acting.hold_own, [1]

    def late(session, user):
        if once:
            once.pop()
            session.commit()
            _link(w, "ben", "none")
        return real(session, user)
    monkeypatch.setattr(acting, "hold_own", late)
    verb, path = call.split()
    body = {"packing_style": "minimalist"} if path == PP else {"notes": "zz-late"}
    r = w.client.request(verb, path, headers=w.api["ben"], json=body)
    assert not once and r.status_code == 404
    _link(w, "ben", w.tid["ben"])
    assert entered(w, "ben") == ALL and "zz-late" not in page(w, "ben", "preferences")


def test_many_saves_for_one_person_at_once(w, tmp_path):
    """A real server: with a mistake in the form or without, each is answered, in turn,
    and so is everything else meanwhile."""
    import httpx
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = {**os.environ, "TX_DATABASE_URL": settings.database_url, "TX_AUTH_REQUIRED": "true",
           "TX_AUTH_COOKIE_SECURE": "false", "TX_AUTO_PROCESS": "false",
           "TX_JWT_SECRET": authn._secret()}
    bad = {**BEN["homes"], "iata": "?"}
    posts = [("homes", bad), ("homes", BEN["homes"]), ("packing", {}), ("packing", BEN["packing"]),
             ("details", BEN["details"]), ("preferences", BEN["preferences"])] * 3
    slow = []

    async def go(server):
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=30) as c:
            for _ in range(300):
                assert server.poll() is None, (tmp_path / "log").read_text()[-2000:]
                try:
                    await c.get("/health")
                    break
                except httpx.TransportError:
                    await asyncio.sleep(0.2)
            saving = asyncio.gather(*(c.post(PAGES[p], headers=w.web["ben"], data=d)
                                      for p, d in posts), return_exceptions=True)
            while not saving.done():
                try:
                    assert (await c.get("/health", timeout=3)).status_code == 200
                except httpx.TimeoutException:
                    slow.append(1)
                    break
                await asyncio.sleep(0.02)
            if slow:
                saving.cancel()
                return []
            return await saving
    with (tmp_path / "log").open("w") as log:
        server = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--port",
                                   str(port), "--log-level", "warning"], cwd=ROOT, env=env,
                                  stdout=log, stderr=subprocess.STDOUT)
        try:
            got = asyncio.run(go(server))
        finally:
            server.kill()
            server.wait()
    assert not slow, "/health wasn't answered"
    assert [getattr(r, "status_code", r) in (200, 303) for r in got] == [True] * len(posts), (
        got, (tmp_path / "log").read_text()[-2000:])
    with SessionLocal() as s:                       # the one from the start, and the three
        assert s.query(m.HomeProfile).filter_by(traveler_id=w.tid["ben"]).count() == 4


def test_a_page_that_saves_nothing_holds_nobody(w):
    """A mistake in the form, a home that isn't theirs, someone they can't act for: by
    the time the page is made, the person isn't held (it may wait for a thread)."""
    held = []

    def watch(conn, cursor, statement, *a):
        if statement.startswith("UPDATE traveler_identities"):
            held.append(conn)

    def let_go(conn):
        held.clear()
    for name, fn in (("after_cursor_execute", watch), ("commit", let_go), ("rollback", let_go)):
        sa.event.listen(engine, name, fn)
    real, seen = Environment.get_template, []

    def get_template(self, *a, **kw):
        seen.append(len(held))
        return real(self, *a, **kw)
    try:
        Environment.get_template = get_template
        for path, data in ((PAGES["homes"], {**BEN["homes"], "iata": "?"}),
                           ("/review/home/delete/999999", {}),
                           (PAGES["packing"], {}),
                           (PAGES["packing"] + "?for=999999", BEN["packing"]),
                           (f"{PAGES['details']}?for={w.tid['cam']}", BEN["details"])):
            before = len(seen)
            w.client.post(path, headers=w.web["ben"], data=data)
            assert len(seen) > before and not any(seen), path
    finally:
        Environment.get_template = real
        for name, fn in (("after_cursor_execute", watch), ("commit", let_go),
                         ("rollback", let_go)):
            sa.event.remove(engine, name, fn)


@pytest.fixture
def ben_is_self(w):
    """Ben's is the server's own traveller, the only one."""
    with SessionLocal() as s:
        others = [x.id for x in s.query(m.TravelerIdentity).filter_by(kind="self")]
        s.query(m.TravelerIdentity).filter_by(kind="self").update({"kind": "guest"})
        s.get(m.TravelerIdentity, w.tid["ben"]).kind = "self"
        s.commit()
    yield
    with SessionLocal() as s:
        for M in PROFILES:
            s.query(M).filter(M.traveler_id.is_(None)).delete()
        t = s.get(m.TravelerIdentity, w.tid["ben"])
        if t is not None:
            t.kind = "guest"
        s.query(m.TravelerIdentity).filter(m.TravelerIdentity.id.in_(others)).update(
            {"kind": "self"}, synchronize_session=False)
        s.commit()


@pytest.mark.parametrize("linked", [True, False])
@pytest.mark.parametrize("part", PAGES)
def test_saving_with_sign_in_off_leaves_whose_it_is(w, ben_is_self, monkeypatch, part, linked):
    if not linked:
        _link(w, "ben", "none")
    monkeypatch.setattr(settings, "auth_required", False)
    r = w.client.post(PAGES[part], data=HERS[part])
    assert r.status_code in (200, 303)
    monkeypatch.setattr(settings, "auth_required", True)
    assert [getattr(ident(w), c) for c in MARKS] == [w.uid["ben"]] * 4
    if not linked:
        assert entered(w, "ada", "ben") == NONE and "zz-her" not in page(w, "ada", part, "ben")


@pytest.mark.parametrize("unlinked", [True, False])
def test_what_names_nobody_goes_with_the_servers_own_traveller(w, ben_is_self, unlinked):
    """A home saved before there was such a traveller: shown as its, deleted as its."""
    with SessionLocal() as s:
        s.add(m.HomeProfile(kind="base", label="zz-ben-old", lat=1.0, lon=1.0, radius_km=50))
        s.commit()
    w.new_trip("ben", owner="ada")
    assert "zz-ben-old" in page(w, "ben", "homes")
    if unlinked:
        _link(w, "ben", "none")
        assert "zz-ben-old" not in page(w, "ada", "homes", "ben")
        with SessionLocal() as s:               # nor if an admin changes who `self` is
            for n, kind in (("ben", "guest"), ("ada", "self")):
                s.get(m.TravelerIdentity, w.tid[n]).kind = kind
                s.flush()
            s.commit()
        assert "zz-ben-old" not in page(w, "ada", "homes")
        with SessionLocal() as s:
            s.get(m.TravelerIdentity, w.tid["ada"]).kind = "guest"
            s.commit()
    purge(w, "ben")
    with SessionLocal() as s:
        assert not s.query(m.HomeProfile).filter_by(label="zz-ben-old").count()


def _next_self(w, n="ada"):
    """An admin changes who `self` is, to someone with no profile of their own."""
    with SessionLocal() as s:
        for M in (m.PackingProfile, m.DiscoveryProfile):
            s.query(M).filter_by(traveler_id=w.tid[n]).delete()
        s.query(m.TravelerIdentity).filter_by(kind="self").update({"kind": "guest"})
        s.get(m.TravelerIdentity, w.tid[n]).kind = "self"
        s.commit()


@pytest.mark.parametrize("unlinked", [True, False])
def test_a_profile_that_names_nobody_is_shown_to_no_one(w, ben_is_self, unlinked):
    """`self` has its own, and an older one names nobody: it can't be the next `self`'s,
    not on the pages, in the API, in a run, on a trip or in their archive."""
    from planning.runner import load_profile
    with SessionLocal() as s:
        s.add(m.PackingProfile(values={"packing_style": "one_bag",
                                       "questionnaire": {"footwear": "varied"}}))
        s.add(m.DiscoveryProfile(values={"food": {"allergies": "zz-ben-nut"}}))
        s.commit()
    assert entered(w, "ben") == ALL                             # his own are still there
    if unlinked:
        _link(w, "ben", "none")
    _next_self(w)
    try:
        assert entered(w, "ada") == NONE
        with SessionLocal() as s:
            u = s.get(m.User, w.uid["ada"])
            assert archive.packing_section(s, u)["profile"] is None
            assert archive.discovery_section(s, u)["profile"] is None
            for kw in ({"traveler_id": w.tid["ada"], "account": u.id}, {}):
                assert load_profile(s, **kw)["packing_style"] != "one_bag"
        trip = w.new_trip("ada", owner="ada")
        w.say("ada", "yes", trip)
        assert w.answer("ada", trip) == "yes"
        assert "zz-ben-nut" not in json.dumps(w.snapshot("ada", trip), default=str)
        # Hers is hers: saving claims nothing of it.
        save(w, "ada", "packing", HERS["packing"])
        save(w, "ada", "preferences", HERS["preferences"])
        assert entered(w, "ada") == NONE
        with SessionLocal() as s:
            assert [s.query(M).filter(M.traveler_id.is_(None)).count() for M in
                    (m.PackingProfile, m.DiscoveryProfile)] == [1, 1]
    finally:
        with SessionLocal() as s:
            s.get(m.TravelerIdentity, w.tid["ada"]).kind = "guest"
            s.commit()


def test_what_was_saved_before_anyone_signed_in_is_the_first_accounts(monkeypatch, tmp_path):
    """Sign-in off and no `self` yet: the pages save for nobody. The first account is
    that person."""
    db = sa.create_engine(f"sqlite:///{tmp_path / 'first.db'}")
    m.Base.metadata.create_all(db)
    monkeypatch.setattr(settings, "auth_required", True)
    with sessionmaker(bind=db, autoflush=False, expire_on_commit=False)() as s:
        s.add_all([m.PackingProfile(values={}), m.DiscoveryProfile(values={}),
                   m.HomeProfile(kind="base", label="x", radius_km=50)])
        t = m.TravelerIdentity(display_name="Ud First", kind="self")
        s.add(t)
        s.commit()
        authn.create_user(s, "ud-first", "zz-invented-pw", traveler_id=t.id, is_admin=True)
        assert [s.query(M).one().traveler_id for M in PROFILES] == [t.id] * 3
        # A second one gets nothing that names nobody.
        s.add(m.PackingProfile(values={}))
        other = m.TravelerIdentity(display_name="Ud Second", kind="self")
        s.add(other)
        s.commit()
        authn.create_user(s, "ud-second", "zz-invented-pw", traveler_id=other.id)
        assert not s.query(m.PackingProfile).filter_by(traveler_id=other.id).count()
    db.dispose()


def _valid(s, user):
    """The account's whole archive, each file against its schema."""
    for path, section, doc, _ in archive.sections(s, user)[0]:
        jsonschema.validate(json.loads(archive._dump(doc)), json.loads(
            (ROOT / "schemas" / "archive" / "v1" / f"{section}.schema.json").read_text()))


def test_an_archive_holds_what_is_still_theirs(w):
    def kept(n):
        with SessionLocal() as s:
            u = s.get(m.User, w.uid[n])
            _valid(s, u)
            return (archive.traveller_section(s, u), archive.packing_section(s, u)["profile"],
                    archive.discovery_section(s, u)["profile"])
    before = kept("ben")
    _link(w, "ben", "none")
    who_, packing, prefs = kept("ben")
    assert who_ == {"traveller": {**before[0]["traveller"], "name": None},
                    "homes": before[0]["homes"], "origins": []}
    assert (packing, prefs) == before[1:]
    # Not what someone else saved since, nor the name of whoever is linked there now.
    save(w, "ada", "homes", HERS["homes"], "ben")
    _link(w, "cam", "none")
    _link(w, "cam", w.tid["ben"])
    save(w, "cam", "details", {**HERS["details"], "display_name": w.name("camnow")})
    who_, packing, prefs = kept("ben")
    assert who_ == {"traveller": None, "homes": [], "origins": []} and (packing, prefs) == before[1:]
    # Linked to another traveller, it is that one's.
    _link(w, "ben", w.tid["gran"])
    text = json.dumps(kept("ben"), default=str)
    assert w.name("gran") in text and "zz-ben" not in text and "one_bag" not in text


# ------------------------------------------------------------------ the upgrade
def test_the_upgrade_marks_what_it_can_tell(tmp_path):
    db_url = f"sqlite:///{tmp_path / 'up.db'}"

    def alembic(*args):
        r = subprocess.run([sys.executable, "-m", "alembic", *args], cwd=ROOT, text=True,
                           env={**os.environ, "TX_DATABASE_URL": db_url}, capture_output=True)
        assert r.returncode == 0, r.stderr[-2000:]
    alembic("upgrade", "0075")
    alembic("downgrade", "0072")
    db = sa.create_engine(db_url)

    def run(sql):
        with db.begin() as c:
            got = c.execute(sa.text(sql))
            return [tuple(r) for r in got] if got.returns_rows else None
    run("INSERT INTO users (id, username, auth_source, is_admin, is_active, traveler_id, "
        "created_at) VALUES ('u', 'ud-u', 'local', 0, 1, 1, '2031-01-01'), "
        "('v', 'ud-v', 'local', 0, 1, 3, '2031-01-01'), ('x', 'ud-x', 'local', 0, 1, 3, "
        "'2031-01-01')")
    run("INSERT INTO traveler_identities (id, display_name, kind, owner_id, profile_user_id) "
        "VALUES (1, 'Ud Linked', 'guest', 'v', 'u'), (2, 'Ud Before', 'guest', NULL, NULL), "
        "(3, 'Ud Pair', 'guest', 'v', NULL), (4, 'Ud Left', 'guest', NULL, 'u'), "
        "(5, 'Ud Linked', 'guest', 'u', NULL)")
    run("INSERT INTO traveler_identities (id, display_name, kind) VALUES (6, 'Ud Me', 'self'), "
        "(7, 'Ud Other me', 'self')")
    # A name on a trip from another server is nobody's traveller, and in nobody's way.
    run("INSERT INTO traveler_identities (id, display_name, kind, owner_id, profile_user_id, "
        "link_id) VALUES (8, 'Ud Pair', 'guest', 'v', 'u', 'zz-link'), "
        "(0, 'Ud Host', 'self', 'u', NULL, 'zz-link')")
    run("INSERT INTO home_profiles (id, kind, label, radius_km, traveler_id) VALUES "
        "(1, 'base', 'old', 50, NULL), (2, 'base', 'older', 50, NULL), (3, 'base', 'u', 50, 1)")
    for table in ("packing_profiles", "discovery_profiles"):
        run(f"INSERT INTO {table} (id, \"values\", created_at, updated_at) VALUES "
            "('b', '{}', '2030-01-02', '2030-01-02'), ('a', '{}', '2030-01-01', '2030-01-01')")
    state = ("SELECT id, display_name, owner_id, details_user_id, homes_user_id, "
             "packing_user_id FROM traveler_identities ORDER BY id")
    after = [(0, "Ud Host", "u", None, None, None), (1, "Ud Linked (2)", "u", "u", "u", "u"),
             (2, "Ud Before", None, None, None, None),      # nothing recorded whose it was
             (3, "Ud Pair", "v", None, None, None),
             (4, "Ud Left", None, "u", "u", "u"),
             (5, "Ud Linked", "u", None, None, None),
             (6, "Ud Me", None, None, None, None), (7, "Ud Other me", None, None, None, None),
             (8, "Ud Pair", "v", None, None, None)]

    def named():
        return [run(f"SELECT id, traveler_id FROM {t} ORDER BY id") for t in (
            "home_profiles", "packing_profiles", "discovery_profiles")]
    alembic("upgrade", "0075")
    assert run(state) == after
    assert named() == [[(1, 6), (2, 6), (3, 1)]] + [[("a", 6), ("b", None)]] * 2
    # Again, after someone saved over the homes that were left.
    run("UPDATE traveler_identities SET homes_user_id = NULL WHERE id = 4")
    alembic("stamp", "0072")
    alembic("upgrade", "0075")
    after[4] = (4, "Ud Left", None, "u", None, "u")
    assert run(state) == after
    assert named() == [[(1, 6), (2, 6), (3, 1)]] + [[("a", 6), ("b", None)]] * 2
    db.dispose()
