"""SPEC-16 §4.1 and §4.2 (D-286, D-299): accounts a household's managers make and look
after. What a manager can do to one and view of it, what they never can, that nothing of
it goes around a sign-in provider, and that what only a password did doesn't outlive a
second step. All data is invented."""
import json
import re
import sys
import threading
from datetime import timedelta
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import (access_review, account_deletion, account_purge, archive, authn, cli, demo,  # noqa: E402
                 household_sharing, households, managed_accounts, mcp_server, oauth, scope, second_step)
from app.config import settings  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.models import (AccountDeletion, AccountEvent, AccountMark, HouseholdMember, JournalEntry,  # noqa: E402
                        PasswordResetToken, PersonalApiToken, ServerSetting, TravelerIdentity, Trip,
                        TripActivity,
                        TripExpense, TripMember, TripTraveler, User, UserIntegration)
from tests.test_household_second_step import home  # noqa: E402, F401  (St family, Ana manages)
from tests.test_two_accounts import _operations  # noqa: E402
from tests.test_second_step import (PW, _access, _all_right, _bearer, _browser, _code,  # noqa: E402
                                    _confirmed, _enrol, _require, _round_trip, _signed_in,
                                    _sso, _user,
                                    mail)  # noqa: F401  (the server's settings, and its clean-up)

pytestmark = pytest.mark.usefixtures("no_travellers_left")
PAGE = "/settings/household"
ACCOUNTS = PAGE + "/accounts"
LINK = "/household/sign-in"
NEW_PW = "a password of my own"


def _allow(on=True):
    with SessionLocal() as s:
        second_step._put(s, managed_accounts.SETTING, "1" if on else "0")
        s.commit()


def _forget():
    for limiter in (managed_accounts._tries, managed_accounts._links, managed_accounts._links_for,
                    managed_accounts._uses, managed_accounts._addresses, managed_accounts._deletions,
                    managed_accounts._quiet):
        limiter._hits.clear()


@pytest.fixture(autouse=True)
def allowed(home):  # noqa: F811
    _forget()
    _allow()
    yield
    with SessionLocal() as s:
        ids = [i for (i,) in s.query(User.id).filter(User.username.like("st-%"))]
        trips = [i for (i,) in s.query(Trip.id).filter(Trip.owner_id.in_(ids))]
        for model in (TripActivity, TripTraveler, TripMember, TripExpense):
            s.query(model).filter(model.trip_id.in_(trips)).delete(synchronize_session=False)
        s.query(JournalEntry).filter(JournalEntry.owner_id.in_(ids)).delete()
        s.query(AccountDeletion).filter(AccountDeletion.user_id.in_(ids)).delete()
        s.query(AccountMark).filter(AccountMark.user_id.in_(ids)).delete()
        s.query(AccountEvent).filter(AccountEvent.actor_id.in_(ids)).delete()
        s.query(Trip).filter(Trip.id.in_(trips)).delete(synchronize_session=False)
        s.query(ServerSetting).filter_by(key=managed_accounts.SETTING).delete()
        s.commit()


def _err(r):
    return "err=" in r.headers.get("location", "")


def _secret(r):
    assert r.status_code == 200, (r.status_code, r.headers.get("location"), r.text[:300])
    assert r.headers["cache-control"] == "no-store"
    return re.search(rf"{LINK}#(yhl_[\w-]+)", r.text).group(1)


def _new(c, username="st-kid", name="Kit st", **data):
    return c.post(ACCOUNTS, data={"username": username, "name": name, **data})


def _uid(username="st-kid"):
    with SessionLocal() as s:
        return s.query(User.id).filter_by(username=username).scalar()


def _use(code, password=NEW_PW, email="", c=None, **data):
    return (c or _browser()).post(LINK + "/finish", data={
        "code": code, "password": password, "repeat": password, "email": email, **data})


def _kid(ids, by="ana", key=None, **data):
    """An account Ana made, and signed in to once by whoever it is for."""
    c = _confirmed(ids[by], f"st-{by}", key)
    code = _secret(_new(c, **data))
    kid = _browser()
    r = _use(code, email="st-kid@example.test", c=kid)
    assert r.status_code == 303 and r.headers["location"].startswith("/account?msg="), r.headers
    return _uid(data.get("username", "st-kid")), kid


def _row(uid):
    with SessionLocal() as s:
        m = s.get(HouseholdMember, uid)
        if m is not None:
            s.expunge(m)
        return m


def _mark(uid):
    with SessionLocal() as s:
        m = s.get(AccountMark, uid)
        s.expunge(m)
        return m


def _waits(uid):
    with SessionLocal() as s:
        return scope.account_waits(s, uid)


def _account(uid):
    with SessionLocal() as s:
        u = s.get(User, uid)
        s.expunge(u)
        return u


def _log(uid):
    with SessionLocal() as s:
        return [e.action for e in s.query(AccountEvent).filter_by(user_id=uid)
                .order_by(AccountEvent.at)]


def _trip(owner, name="Kit's lake week", **kw):
    with SessionLocal() as s:
        t = Trip(name=name, owner_id=owner, start_date="2031-06-01", end_date="2031-06-05", **kw)
        s.add(t)
        s.flush()
        s.add(TripActivity(trip_id=t.id, type="note", values={"name": "Firm swim"},
                           starts_at="2031-06-02T10:00"))
        s.commit()
        return t.id


def _signs_in(username="st-kid", pw=NEW_PW):
    r = _browser().post("/login", data={"username": username, "password": pw})
    return r.status_code == 303 and r.headers["location"] == "/"


# ------------------------------------------------------------------ making one
def test_a_manager_makes_one_and_the_person_chooses_the_password(home, mail):  # noqa: F811
    ana = _confirmed(home["ana"], "st-ana")
    r = _new(ana)
    code, uid = _secret(r), _uid()
    row, account = _row(uid), _account(uid)
    assert (row.managed, row.role, row.household_id) == (True, "member", home["home"])
    assert account.password_hash is None and not account.is_admin and not account.share_with_admins
    assert code not in str([getattr(_mark(uid), c.key) for c in AccountMark.__table__.columns])     # only its hash
    assert code not in ana.get(PAGE).text                       # shown once
    # Opening it uses nothing up, and says whose it is.
    for _ in range(2):
        shown = _browser().post(LINK, data={"code": f"https://x.example/household/sign-in#{code}"})
        assert "st-kid" in shown.text and "New password" in shown.text
    kid = _browser()
    assert _use(code, c=kid).headers["location"].startswith("/account")
    assert kid.get("/account").status_code == 200               # no email is asked for
    assert _signs_in()
    # Once.
    assert _use(code, "another").status_code == 400 and _signs_in()
    page = kid.get("/account").text
    assert "Your account is managed" in page and "st-ana" in page
    assert "household_account_created" in _log(uid) and "household_password_set" in _log(uid)


def test_the_setting_is_off_until_an_admin_turns_it_on(home):  # noqa: F811
    _allow(False)
    ana = _confirmed(home["ana"], "st-ana")
    assert _err(_new(ana)) and _uid() is None
    assert ana.post("/users/household-accounts", data={"on": "1"}).status_code == 403
    boss = _signed_in(_user("st-boss", admin=True), mfa=False)
    assert "msg=" in boss.post("/users/household-accounts", data={"on": "1"}).headers["location"]
    _secret(_new(ana))
    boss.post("/users/household-accounts", data={"on": "0"})
    assert _err(_new(ana, "st-kid2"))
    # A manager who is an admin always may; an admin who manages nothing never.
    with SessionLocal() as s:
        s.get(User, home["ana"]).is_admin = True
        s.commit()
    _secret(_new(ana, "st-kid3"))
    assert _new(_confirmed(_uid("st-boss"), "st-boss"), "st-kid4").status_code == 404


def test_who_cannot_make_one(home):  # noqa: F811
    assert _new(_confirmed(home["ben"], "st-ben")).status_code == 403          # a member
    assert _new(_confirmed(_user("st-out"), "st-out")).status_code == 404      # in no household
    r = _new(_signed_in(home["ana"], mfa=False))                               # not confirmed
    assert r.headers["location"].startswith("/account/confirm")
    with SessionLocal() as s:
        token = oauth.create_pat(s, s.get(User, home["ana"]), "st-t", mfa=False)[1]
    assert _browser().post(ACCOUNTS, headers=_bearer(token), data={"username": "st-kid"}
                           ).status_code == 403
    assert _uid() is None


@pytest.mark.parametrize("bad", ["", " ", "a b", "st@kid", "st/kid", "x" * 65, "st\nkid", "st\u202ekid"])
def test_a_username_is_one_plain_word(home, bad):  # noqa: F811
    assert _err(_new(_confirmed(home["ana"], "st-ana"), bad))


@pytest.mark.parametrize("person", ["-1", "0", "x", "99999999999999999999", "1 or 1", "²"])
def test_a_person_who_is_no_number_or_not_there(home, person):  # noqa: F811
    assert _new(_confirmed(home["ana"], "st-ana"), person=person).status_code == 404


def test_only_a_taken_username_is_told(home):  # noqa: F811
    ana = _confirmed(home["ana"], "st-ana")
    assert "username+is+taken" in _new(ana, "ST-Ben").headers["location"]
    a = _new(ana, "st-kid1", "Kim st", email="st-ben@example.test")            # somebody's
    b = _new(ana, "st-kid2", "Kay st", email="st-new@example.test")            # nobody's
    assert _account(_uid("st-kid1")).email is None and _account(_uid("st-kid2")).email is None

    def plain(r):
        text = re.sub(r"yhl_[\w-]+|[0-9a-f-]{36}|st-kid\d|K(im|ay) st", "", r.text)
        return "".join(re.sub(r"<li.*?</li>", "", text, flags=re.S).split())
    assert plain(a) == plain(b)
    # Asking and asking is stopped, for names that are taken as for others.
    managed_accounts._tries._hits.clear()
    said = [_new(ana, "st-ben").headers["location"] for _ in range(settings.login_rate_limit + 1)]
    assert "too+many" in said[-1] and "too+many" not in said[-2]


def test_ten_and_releasing_makes_no_room(home, monkeypatch):  # noqa: F811
    monkeypatch.setattr(managed_accounts, "MAX_ACCOUNTS", 2)
    ana = _confirmed(home["ana"], "st-ana")
    for n in (1, 2):
        _secret(_new(ana, f"st-kid{n}", f"Kid {n}"))
    assert _err(_new(ana, "st-kid3", "Kid 3"))
    assert not _err(ana.post(f"{ACCOUNTS}/{_uid('st-kid1')}/release"))
    assert "in+30+days" in _new(ana, "st-kid3", "Kid 3").headers["location"]
    # Nor does another household of the same manager's.
    ana.post(PAGE + "/close")
    ana.post(PAGE + "/create", data={"name": "St again"})
    assert "in+30+days" in _new(ana, "st-kid3", "Kid 3").headers["location"]


def test_the_limit_holds_for_two_at_once(home, monkeypatch):  # noqa: F811
    monkeypatch.setattr(managed_accounts, "MAX_ACCOUNTS", 1)
    clients = [_confirmed(home["ana"], "st-ana") for _ in range(2)]
    done = []
    threads = [threading.Thread(target=lambda c=c, n=n: done.append(
        _new(c, f"st-kid{n}", f"Kid {n}").status_code)) for n, c in enumerate(clients)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    with SessionLocal() as s:
        assert s.query(HouseholdMember).filter_by(household_id=home["home"], managed=True).count() == 1


def test_a_person_without_a_login_becomes_one(home):  # noqa: F811
    """What was entered is theirs; Ana's trips open, others wait for their owner; and
    nothing of theirs counts on a trip before they say so."""
    mia = home["mia"]
    mine, bens = _trip(home["ana"], "St mine"), _trip(home["ben"], "St bens")
    with SessionLocal() as s:
        s.add_all([TripTraveler(trip_id=t, traveler_id=mia) for t in (mine, bens)])
        s.get(TravelerIdentity, mia).nationality = "CA"
        s.commit()
    uid, kid = _kid(home, person=str(mia))
    with SessionLocal() as s:
        t, u = s.get(TravelerIdentity, mia), s.get(User, uid)
        assert (u.traveler_id, t.owner_id, t.household_id, t.nationality) == (mia, uid, None, "CA")
        assert not scope.can_act_for(s, s.get(User, home["ana"]), mia)
        waits = {r.trip_id: r.awaiting_owner for r in s.query(TripTraveler).filter_by(traveler_id=mia)}
        assert waits == {mine: False, bens: True}
        from app.trips import who
        assert mia not in {p.id for p in who.preference_split(s, mine)[0]}      # D-289
    assert kid.get(f"/trips/{mine}").status_code == 200
    assert kid.get(f"/trips/{bens}").status_code == 404


def test_somebody_elses_person_is_not_there(home):  # noqa: F811
    with SessionLocal() as s:
        t = TravelerIdentity(display_name="Zed st", kind="guest", owner_id=home["ben"])
        s.add(t)
        s.commit()
        theirs = t.id
    assert _new(_confirmed(home["ana"], "st-ana"), person=str(theirs)).status_code == 404


def test_no_path_makes_an_existing_account_managed(home):  # noqa: F811
    """Only `create` writes the mark, on a row it adds. Joining, asking to be linked and
    its approval, and an archive's claim all leave it alone."""
    source = "\n".join(p.read_text() for p in (Path(households.__file__).parent).rglob("*.py"))
    assert len(re.findall(r"^ +managed=True, invited_by=", source, re.M)) == 1
    assert not re.search(r"\.managed\s*=\s*True|[\"']managed[\"']\s*:\s*True", source)
    ana, out = _signed_in(home["ana"], mfa=False), _user("st-out")
    ana.post(PAGE + "/invite", data={"who": "st-out"})
    with SessionLocal() as s:
        invite = households.incoming(s, s.get(User, out))[0]["id"]
    _signed_in(out, mfa=False).post(f"{PAGE}/invitations/{invite}/accept")
    assert _row(out).managed is False
    ana = _confirmed(home["ana"], "st-ana")
    for what in ("link", "off", "on", "sign-out", "clear-step", "delete", "keep", "release"):
        for who in (home["ben"], out, home["ana"], "nobody"):
            r = ana.post(f"{ACCOUNTS}/{who}/{what}", data={"confirm_username": "st-out"})
            assert r.status_code == 404, (what, who)
    assert _signs_in("st-out", PW)
    assert "taken" in _new(ana, "st-out").headers["location"]


# ------------------------------------------------------------------ viewing
@pytest.fixture
def seen(home):  # noqa: F811
    """Kit's own trip with a proposal and a cost, one Kit only travels on, and a copy."""
    uid, kid = _kid(home)
    own, other = _trip(uid), _trip(_user("st-pal"), "Pal's trip")
    copy = _trip(uid, "Copy trip", source="linked")
    with SessionLocal() as s:
        tid = s.get(User, uid).traveler_id
        s.add(TripTraveler(trip_id=other, traveler_id=tid))
        s.add(TripTraveler(trip_id=own, traveler_id=tid))
        s.add(TripMember(trip_id=other, user_id=uid))
        s.add(TripActivity(trip_id=own, type="dining", values={"name": "Secret maybe"},
                           proposed_start="2031-06-03T10:00"))
        s.add(TripExpense(trip_id=own, owner_id=uid, payer_id=tid, title="Hidden ice cream",
                          amount="5", currency="EUR", spent_on="2031-06-02"))
        s.commit()
    return {**home, "kid": uid, "own": own, "other": other, "copy": copy, "c": kid}


def _as_mcp(uid, fn, **kw):
    was = mcp_server._caller_id.set(uid)
    try:
        return fn(**kw)
    finally:
        mcp_server._caller_id.reset(was)


def test_a_manager_views_the_trips_it_owns_and_nothing_else(seen):
    ana = _signed_in(seen["ana"], mfa=False)
    for path in (f"/trips/{seen['own']}", f"/api/v1/trips/{seen['own']}",
                 f"/trips/{seen['own']}/map.json", f"/api/v1/trips/{seen['own']}/expenses"):
        r = ana.get(path)
        assert r.status_code == 200, path
        assert "Secret maybe" not in r.text and "Hidden ice cream" not in r.text, path
    snap = ana.get(f"/api/v1/trips/{seen['own']}").json()
    assert (snap["trip"]["my_role"], snap["trip"]["can_edit"], snap["trip"]["managed_account"]) == (
        "viewer", False, "st-kid")
    assert snap["packing"] is None or not snap["packing"].get("items")
    assert _as_mcp(seen["ana"], mcp_server.get_trip, trip_id=seen["own"])["trip"]["my_role"] == "viewer"
    for t in (seen["other"], seen["copy"]):
        assert ana.get(f"/trips/{t}").status_code == 404
        assert ana.get(f"/api/v1/trips/{t}").status_code == 404
        with pytest.raises(Exception, match="404"):
            _as_mcp(seen["ana"], mcp_server.get_trip, trip_id=t)


def test_the_same_role_everywhere_as_a_share_gives(seen):
    """§4.2: one rule. A manager gets no more than somebody it was shared with."""
    pal = _uid("st-pal")
    with SessionLocal() as s:
        s.add(TripMember(trip_id=seen["own"], user_id=pal))
        s.commit()
    a, b = (_signed_in(u, mfa=False) for u in (seen["ana"], pal))
    for path in ("", "/expenses", "/map", "/shares", "/travelers", "/packing", "/discovery-places"):
        ra, rb = (c.get(f"/api/v1/trips/{seen['own']}{path}") for c in (a, b))
        assert ra.status_code == rb.status_code, path
        if ra.status_code == 200:
            body = json.dumps(ra.json()).replace('"managed_account": "st-kid"', '"managed_account": null')
            assert body == json.dumps(rb.json()), path


def test_a_view_changes_nothing_and_takes_nothing_away(seen):
    ana, own = _signed_in(seen["ana"], mfa=False), seen["own"]
    assert ana.patch(f"/api/v1/trips/{own}", json={"name": "x"}).status_code == 403
    assert ana.delete(f"/api/v1/trips/{own}").status_code in (403, 404)
    assert ana.post(f"/trips/{own}/delete").status_code == 403
    assert ana.post(f"/trips/{own}/share", data={"user_id": seen["ben"]}).status_code == 403
    assert ana.get(f"/trips/{own}/timeline.pdf").status_code == 403
    assert ana.get(f"/api/v1/trips/{own}/timeline.pdf").status_code == 403
    assert ana.post(f"/trips/{own}/trip-file").status_code in (403, 404)
    assert ana.post("/api/v1/journal", json={"entry_date": "2031-06-02", "body": "x",
                                             "trip_id": own}).status_code == 404
    with SessionLocal() as s:
        assert s.get(Trip, own).name == "Kit's lake week"
        user = s.get(User, seen["ana"])
        assert own not in {t.id for t in archive.trips_for(s, user)}


def test_no_address_of_a_trip_shows_or_changes_more(seen):
    """Every route with a trip in it, as the manager: no proposal, no cost, no change."""
    with SessionLocal() as s:
        ids = {"trip_id": seen["own"], "traveler_id": str(s.get(User, seen["kid"]).traveler_id),
               "expense_id": s.query(TripExpense.id).filter_by(trip_id=seen["own"]).scalar(),
               "activity_id": s.query(TripActivity.id).filter_by(trip_id=seen["own"],
                                                                 type="dining").scalar()}

    def rows():
        with SessionLocal() as s:
            return [sorted(str([getattr(r, c.key) for c in model.__table__.columns])
                           for r in s.query(model).filter(col == seen["own"]))
                    for model, col in ((Trip, Trip.id), *((m, m.trip_id) for m in (
                        TripActivity, TripTraveler, TripMember, TripExpense, JournalEntry)))]
    before, ana, bad, n = rows(), _signed_in(seen["ana"], mfa=False), [], 0
    for method, path, _ in _operations():
        if "{trip_id}" not in path:
            continue
        n += 1
        kw = {} if method == "get" else {"json": {}} if path.startswith("/api") else {"data": {}}
        r = ana.request(method, re.sub(r"{(\w+)}", lambda m: ids.get(m[1], "1"), path), **kw)
        if (r.status_code >= 500 or "Secret maybe" in r.text or "Hidden ice cream" in r.text
                or rows() != before):
            bad.append(f"{method} {path}: {r.status_code}")
            before = rows()
    assert n > 100 and not bad, "\n".join(bad)


def test_it_is_in_no_list_unless_asked_for(seen):
    ana, name = _signed_in(seen["ana"], mfa=False), "lake week"
    for path in ("/", "/trips", "/trips?q=lake", "/trips/list?q=lake", "/journal", "/inbox",
                 "/api/v1/trips", "/api/v1/dashboard", "/api/v1/trips?support=true"):
        r = ana.get(path)
        assert r.status_code == 200 and name not in r.text, path
    assert _as_mcp(seen["ana"], mcp_server.list_trips)["trips"] == []
    assert name in ana.get("/trips?managed=true").text
    assert "st-kid's trip" in ana.get("/trips?managed=true").text.replace("&#39;", "'")
    asked = ana.get("/api/v1/trips?managed=true").json()
    assert [(t["id"], t["managed_account"]) for t in asked] == [(seen["own"], "st-kid")]
    assert [t["id"] for t in _as_mcp(seen["ana"], mcp_server.list_trips, managed=True)["trips"]
            ] == [seen["own"]]


def test_never_its_inbox_journal_documents_or_profiles(seen):
    with SessionLocal() as s:
        e = JournalEntry(owner_id=seen["kid"], entry_date="2031-06-02", body="dear diary",
                         trip_id=seen["own"])
        s.add(e)
        s.commit()
        entry, tid = e.id, s.get(User, seen["kid"]).traveler_id
        assert not scope.can_act_for(s, s.get(User, seen["ana"]), tid)
    ana = _signed_in(seen["ana"], mfa=False)
    assert ana.get(f"/api/v1/journal/{entry}").status_code == 404
    assert "dear diary" not in ana.get(f"/trips/{seen['own']}").text
    assert ana.get("/api/v1/me/discovery-profile", params={"for": tid}).status_code == 404
    assert ana.get("/api/v1/me/packing-profile", params={"for": tid}).status_code == 404


def test_nobody_else_sees_a_thing(seen):
    """A plain member, a server admin, another household's manager; and Ana herself once
    she steps down, or the account is released."""
    boss, eve = _user("st-boss", admin=True), _user("st-other")
    with SessionLocal() as s:
        households.create(s, s.get(User, eve), "St others")

    def sees(uid):
        c = _signed_in(uid, mfa=False)
        codes = {c.get(f"/trips/{seen['own']}").status_code,
                 c.get(f"/api/v1/trips/{seen['own']}").status_code}
        listed = seen["own"] in c.get("/api/v1/trips?managed=true&support=true").text
        assert codes == ({200} if listed else {404})
        return listed
    assert sees(seen["ana"]) and not any(sees(u) for u in (seen["ben"], boss, eve))
    _signed_in(seen["ana"], mfa=False).post(f"{PAGE}/members/{seen['ben']}/manager")
    assert sees(seen["ben"])
    _signed_in(seen["ana"], mfa=False).post(f"{PAGE}/step-down")
    assert not sees(seen["ana"]) and sees(seen["ben"])
    assert not _err(_confirmed(seen["ben"], "st-ben").post(f"{ACCOUNTS}/{seen['kid']}/release"))
    assert not sees(seen["ben"])


def test_everyone_on_the_trip_is_told_and_so_is_the_person(seen):
    pal = _uid("st-pal")
    with SessionLocal() as s:
        s.add(TripMember(trip_id=seen["own"], user_id=pal))
        s.commit()
    ana = _signed_in(seen["ana"], mfa=False)
    ana.get(f"/trips/{seen['own']}")
    ana.get(f"/trips/{seen['own']}")
    assert _log(seen["kid"]).count("household_viewed") == 1                   # once a day
    for c in (seen["c"], _signed_in(pal, mfa=False)):
        assert "st-ana" in c.get(f"/trips/{seen['own']}").text
        assert [m["username"] for m in c.get(f"/api/v1/trips/{seen['own']}/shares").json()["managers"]
                ] == ["st-ana"]
    page = seen["c"].get("/account").text
    assert "Who looked at your trips" in page and "st-ana on" in page
    assert "manages your account" in _access(seen["c"])[0]


# ------------------------------------------------------------------ the sign-in link
def test_a_new_link_is_never_quiet(home, mail):  # noqa: F811
    uid, kid = _kid(home)
    _signed_in(home["ana"], mfa=False).post(f"{PAGE}/members/{home['ben']}/manager")
    with SessionLocal() as s:
        refresh = authn.create_refresh_token(s, s.get(User, uid))
    mail.clear()
    code = _secret(_confirmed(home["ana"], "st-ana").post(f"{ACCOUNTS}/{uid}/link"))
    assert kid.get("/account").status_code == 303                              # signed out
    assert _browser().post("/api/v1/auth/refresh", json={"refresh": refresh}).status_code == 401
    assert "household_sign_in_link" in _log(uid)
    assert {to for to, *_ in mail} == {"st-kid@example.test", "st-ben@example.test",
                                       "st-ana@example.test"}
    assert not any(code in body or "st-ana" in body.split("Account:")[0] for *_, body in mail)
    # An earlier link stops with the next one.
    newer = _secret(_confirmed(home["ana"], "st-ana").post(f"{ACCOUNTS}/{uid}/link"))
    assert _use(code).status_code == 400
    assert _use(newer, "yet another").status_code == 303


def test_using_up_other_mail_does_not_hide_a_link(home, mail):  # noqa: F811
    uid, _ = _kid(home)
    ana = _signed_in(home["ana"], mfa=False)
    for _ in range(25):
        ana.post(f"{ACCOUNTS}/{uid}/sign-out")
    mail.clear()
    _secret(_confirmed(home["ana"], "st-ana").post(f"{ACCOUNTS}/{uid}/link"))
    assert "st-kid@example.test" in {to for to, *_ in mail}


def test_links_are_few_and_end(home):  # noqa: F811
    uid, _ = _kid(home)
    ana = _confirmed(home["ana"], "st-ana")
    codes = [_secret(ana.post(f"{ACCOUNTS}/{uid}/link")) for _ in range(3)]
    assert _err(ana.post(f"{ACCOUNTS}/{uid}/link"))
    with SessionLocal() as s:
        s.get(AccountMark, uid).link_expires_at = second_step._now() - timedelta(seconds=1)
        s.commit()
    assert _use(codes[-1]).status_code == 400


def test_a_link_stops_with_the_manager_who_made_it(home):  # noqa: F811
    uid, _ = _kid(home)
    _signed_in(home["ana"], mfa=False).post(f"{PAGE}/members/{home['ben']}/manager")
    code = _secret(_confirmed(home["ben"], "st-ben").post(f"{ACCOUNTS}/{uid}/link"))
    _signed_in(home["ben"], mfa=False).post(f"{PAGE}/step-down")
    assert _use(code).status_code == 400 and _mark(uid).link_hash is None


def test_a_link_works_once_for_two_at_the_same_moment(home):  # noqa: F811
    code = _secret(_new(_confirmed(home["ana"], "st-ana")))
    done = []
    threads = [threading.Thread(target=lambda p=p: done.append(_use(code, p).status_code))
               for p in ("first pw", "second pw")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(done) == [303, 400]
    assert _signs_in(pw="first pw") != _signs_in(pw="second pw")


def test_a_link_ends_a_reset_somebody_else_asked_for(home):  # noqa: F811
    uid, _ = _kid(home)
    with SessionLocal() as s:
        reset = authn.create_reset_token(s, s.get(User, uid))
    _secret(_confirmed(home["ana"], "st-ana").post(f"{ACCOUNTS}/{uid}/link"))
    assert _browser().post(f"/reset/{reset}", data={"password": "x", "confirm": "x"}).status_code == 400
    with SessionLocal() as s:
        assert s.query(PasswordResetToken).filter_by(user_id=uid, used_at=None).count() == 0


def test_an_address_somebody_else_put_there_goes_with_the_new_link(home, mail):  # noqa: F811
    uid, kid = _kid(home)
    kid.post("/account/email", data={"email": "st-thief@example.test", "current_password": NEW_PW})
    assert _account(uid).email == "st-thief@example.test"
    code = _secret(_confirmed(home["ana"], "st-ana").post(f"{ACCOUNTS}/{uid}/link"))
    assert "st-thief@" not in _browser().post(LINK, data={"code": code}).text
    mail.clear()
    assert _use(code, "kit's own").status_code == 303
    assert _account(uid).email is None
    _browser().post("/forgot", data={"identifier": "st-kid"})
    assert not any("/reset/" in body for *_, body in mail)


@pytest.mark.parametrize("code", ["", "yhl_", "yhl_" + "x" * 5000, "%00", "é" * 40, "' or 1=1 --"])
def test_a_wrong_code_says_nothing(home, code):  # noqa: F811
    _new(_confirmed(home["ana"], "st-ana"))
    for r in (_browser().post(LINK, data={"code": code}), _use(code)):
        assert r.status_code == 400 and "st-kid" not in r.text


def test_the_link_leads_to_the_second_step_like_a_password(home):  # noqa: F811
    """Where one is required it is set up right away, and an account that has one is
    asked for its code: a link alone is no way past it."""
    key, _ = _enrol(home["ana"])
    _require()
    ana = _confirmed(home["ana"], "st-ana", key)
    kid = _browser()
    r = _use(_secret(_new(ana)), c=kid)
    assert r.headers["location"].startswith("/second-step/setup")
    assert kid.get("/account").status_code == 303
    shown = kid.post("/second-step/setup/key").text
    k = re.search(r"<code[^>]*>([A-Z2-7 ]{39})</code>", shown).group(1).replace(" ", "")
    assert kid.post("/second-step/setup", data={"code": _code(k)}).status_code == 200
    assert kid.get("/account").status_code == 200
    uid = _uid()
    with SessionLocal() as s:
        assert second_step.has_proven(s, s.get(User, uid))
    again = _browser()
    r = _use(_secret(ana.post(f"{ACCOUNTS}/{uid}/link")), "third pw", c=again)
    assert r.headers["location"].startswith("/second-step?")
    assert again.get("/account").status_code == 303


# ------------------------------------------------------------------ only Run·dere's own sign-in
@pytest.fixture
def forced(monkeypatch):
    monkeypatch.setattr(settings, "oidc_enabled", True)
    monkeypatch.setattr(settings, "oidc_issuer", "https://idp.test")
    monkeypatch.setattr(settings, "oidc_client_id", "st")
    monkeypatch.setattr(settings, "oidc_force_hosts", "sso.example.test")


@pytest.mark.parametrize("admin", [False, True])
def test_an_address_that_requires_sso_makes_no_account_and_no_link(home, forced, admin):  # noqa: F811
    uid, _ = _kid(home)
    with SessionLocal() as s:
        s.get(User, home["ana"]).is_admin = admin
        s.commit()
    ana = _confirmed(home["ana"], "st-ana")
    waiting = _secret(ana.post(f"{ACCOUNTS}/{uid}/link"))
    for host in ("sso.example.test", "SSO.example.test.", "sso.example.test:8443"):
        h = {"host": host}
        assert _err(ana.post(ACCOUNTS, headers=h, data={"username": "st-kid2", "name": "K"}))
        assert _err(ana.post(f"{ACCOUNTS}/{uid}/link", headers=h))
        assert ana.get("/api/v1/me/household/accounts", headers=h).json()["can_create"] is False
        r = _browser().post(LINK + "/finish", headers=h, data={
            "code": waiting, "password": "x", "repeat": "x"})
        assert r.status_code == 400
    assert _uid("st-kid2") is None and _use(waiting, "elsewhere").status_code == 303
    # What isn't about passwords works there too.
    assert not _err(ana.post(f"{ACCOUNTS}/{uid}/off", headers={"host": "sso.example.test"}))


def test_the_link_is_for_an_address_where_it_works(home, forced, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "public_base_url", "https://sso.example.test")
    assert f"http://testserver{LINK}#yhl_" in _new(_confirmed(home["ana"], "st-ana")).text


@pytest.mark.parametrize("admin", [False, True])
def test_behind_a_trusted_proxy_there_are_none(home, monkeypatch, admin):  # noqa: F811
    uid, _ = _kid(home)
    with SessionLocal() as s:
        s.get(User, home["ana"]).is_admin = admin
        s.commit()
    ana = _confirmed(home["ana"], "st-ana")
    waiting = _secret(ana.post(f"{ACCOUNTS}/{uid}/link"))
    monkeypatch.setattr(settings, "auth_proxy_header_trust", True)
    assert _err(_new(ana, "st-kid2")) and _err(ana.post(f"{ACCOUNTS}/{uid}/link"))
    assert _use(waiting).status_code == 400
    # A name a manager chose is nobody's by what the proxy calls them.
    assert _browser().get("/account", headers={"x-forwarded-user": "st-kid"}).status_code == 303


@pytest.mark.parametrize("source,subject", [("oidc", "oidc:x"), ("proxy", "proxy:st-kid"),
                                            ("local", "oidc:x")])          # turned back on by an admin
def test_a_providers_account_gets_no_link_and_stays_managed(home, source, subject):  # noqa: F811
    uid, _ = _kid(home)
    ana = _confirmed(home["ana"], "st-ana")
    waiting = _secret(ana.post(f"{ACCOUNTS}/{uid}/link"))
    with SessionLocal() as s:
        u = s.get(User, uid)
        u.auth_source, u.external_subject = source, subject
        s.commit()
    assert _err(ana.post(f"{ACCOUNTS}/{uid}/link")) and _use(waiting).status_code == 400
    assert _row(uid).managed
    for what in ("sign-out", "off", "on"):
        assert not _err(ana.post(f"{ACCOUNTS}/{uid}/{what}")), what


def test_a_name_a_manager_chose_does_not_catch_somebody_from_sso(home, monkeypatch):  # noqa: F811
    """Whoever signs in at the provider by that name isn't taken into an account that
    somebody here manages. The person themself moves it, signed in."""
    uid, kid = _kid(home)
    c, r = _sso(monkeypatch, "st-kid")
    assert r.headers["location"].startswith("/login?error") and c.get("/account").status_code == 303
    page = c.get(r.headers["location"]).text
    assert "already used here" in page and "household" not in page and "st-ana" not in page
    assert _account(uid).external_subject is None
    assert "/oidc/login?next=/account" in kid.get("/account").text
    _round_trip(kid, "/oidc/login?next=/account")
    assert (_account(uid).auth_source, _row(uid).managed) == ("oidc", True)
    assert _err(_confirmed(home["ana"], "st-ana").post(f"{ACCOUNTS}/{uid}/link"))


@pytest.mark.parametrize("released", [False, True])
def test_danas_first_sso_sign_in(home, monkeypatch, released):  # noqa: F811
    """A manager makes st-dana before Dana ever signs in at the provider, and may release it.
    Dana gets in only once an admin says it is hers, and whoever was in is out."""
    uid, squatter = _kid(home, username="st-dana")
    if released:
        _confirmed(home["ana"], "st-ana").post(f"{ACCOUNTS}/{uid}/release")
        squatter.post("/login", data={"username": "st-dana", "password": NEW_PW})
    dana, r = _sso(monkeypatch, "st-dana")
    assert "already+used" in r.headers["location"].replace("%20", "+")
    assert _account(uid).external_subject is None and dana.get("/account").status_code == 303
    bid = _user("st-boss", admin=True)
    key, _ = _enrol(bid)
    boss = _confirmed(bid, "st-boss", key)
    assert "msg=" in boss.post(f"/users/{uid}/allow-sso").headers["location"]
    dana, _ = _sso(monkeypatch, "st-dana")
    assert dana.get("/account").status_code == 200 and squatter.get("/account").status_code == 303
    assert not _signs_in("st-dana")


# ------------------------------------------------------------------ looking after one
def test_off_and_on_but_never_over_an_admin(home):  # noqa: F811
    uid, kid = _kid(home)
    ana = _signed_in(home["ana"], mfa=False)
    ana.post(f"{ACCOUNTS}/{uid}/off")
    assert kid.get("/account").status_code == 303 and not _signs_in()
    ana.post(f"{ACCOUNTS}/{uid}/on")
    assert _signs_in()
    boss = _signed_in(_user("st-boss", admin=True), mfa=False)
    boss.post(f"/users/{uid}/active")
    assert _err(ana.post(f"{ACCOUNTS}/{uid}/on")) and not _signs_in()
    boss.post(f"/users/{uid}/active")
    ana.post(f"{ACCOUNTS}/{uid}/off")
    boss.post(f"/users/{uid}/active")                  # an admin's say from here on
    boss.post(f"/users/{uid}/active")
    assert _err(ana.post(f"{ACCOUNTS}/{uid}/on"))


def test_clearing_a_lost_step_lets_nobody_in(home, mail):  # noqa: F811
    uid, _ = _kid(home)
    _enrol(uid)
    ana = _confirmed(home["ana"], "st-ana")
    assert _signed_in(home["ana"], mfa=False).post(f"{ACCOUNTS}/{uid}/clear-step").headers[
        "location"].startswith("/account/confirm")
    mail.clear()
    assert not _err(ana.post(f"{ACCOUNTS}/{uid}/clear-step"))
    with SessionLocal() as s:
        assert not second_step.enrolled(s, s.get(User, uid))
    assert "household_step_cleared" in _log(uid)
    assert any(to == "st-kid@example.test" and "manager of your household" in body
               for to, _, body in mail)
    assert _err(ana.post(f"{ACCOUNTS}/{uid}/clear-step"))
    ben = _confirmed(home["ben"], "st-ben")
    assert ben.post(f"{ACCOUNTS}/{uid}/clear-step").status_code == 403


def test_deleting_takes_the_seven_days_and_a_manager_can_cancel(home, mail, monkeypatch):  # noqa: F811
    monkeypatch.setattr(account_deletion, "send_email", lambda *a: mail.append(a))
    uid, kid = _kid(home)
    trip = _trip(uid)
    ana = _confirmed(home["ana"], "st-ana")
    assert _err(ana.post(f"{ACCOUNTS}/{uid}/delete", data={"confirm_username": "st-kit"}))
    assert not _account(uid).deletion_due_at
    mail.clear()
    assert not _err(ana.post(f"{ACCOUNTS}/{uid}/delete", data={"confirm_username": "st-kid"}))
    left = account_deletion._aware(_account(uid).deletion_due_at) - second_step._now()
    assert timedelta(days=6) < left <= timedelta(days=7)
    assert any("A manager of your household asked" in b for *_, b in mail)
    assert ana.get(f"/trips/{trip}").status_code == 404            # no view of one going
    kid = _browser()
    kid.post("/login", data={"username": "st-kid", "password": NEW_PW})
    assert "Only a manager or an administrator" in kid.get("/account/delete").text
    assert kid.post("/account/delete/cancel").status_code == 400
    assert not _err(ana.post(f"{ACCOUNTS}/{uid}/keep"))
    assert _account(uid).deletion_due_at is None
    # One the person asked for is theirs to cancel.
    with SessionLocal() as s:
        u = s.get(User, uid)
        account_deletion.request(s, u, actor=u, choices={})
    assert _err(ana.post(f"{ACCOUNTS}/{uid}/keep"))


def test_a_purge_leaves_nothing_and_says_who_asked_in_general(home):  # noqa: F811
    uid, _ = _kid(home)
    ana = _confirmed(home["ana"], "st-ana")
    ana.post(f"{ACCOUNTS}/{uid}/delete", data={"confirm_username": "st-kid"})
    account_deletion.run_due(SessionLocal, now=second_step._now() + timedelta(days=8), mailbox=False)
    assert _row(uid) is None and _uid() is None
    with SessionLocal() as s:
        last = s.query(AccountEvent).filter_by(action="account_deleted").order_by(
            AccountEvent.at.desc()).first()
        assert (last.detail, last.actor_id, last.user_id) == ("by a household manager", None, None)


def test_release_is_for_good(home):  # noqa: F811
    uid, kid = _kid(home)
    ana = _confirmed(home["ana"], "st-ana")
    waiting = _secret(ana.post(f"{ACCOUNTS}/{uid}/link"))
    ana.post(f"{ACCOUNTS}/{uid}/off")
    assert not _err(ana.post(f"{ACCOUNTS}/{uid}/release"))
    row = _row(uid)
    assert (row.managed, row.role, _mark(uid).link_hash) == (False, "member", None)
    assert _mark(uid).released_by == home["ana"] and kid.get("/account").status_code == 303
    assert _signs_in() and _use(waiting).status_code == 400
    for what in ("link", "off", "release"):
        assert ana.post(f"{ACCOUNTS}/{uid}/{what}").status_code == 404
    c = _browser()
    c.post("/login", data={"username": "st-kid", "password": NEW_PW})
    assert not _err(c.post(PAGE + "/leave"))


def test_it_cannot_leave_be_removed_or_manage(home):  # noqa: F811
    uid, kid = _kid(home)
    ana = _signed_in(home["ana"], mfa=False)
    assert _err(kid.post(PAGE + "/leave")) and _err(ana.post(f"{PAGE}/members/{uid}/remove"))
    assert _err(ana.post(f"{PAGE}/members/{uid}/manager"))
    assert _err(kid.post(PAGE + "/create", data={"name": "St mine"}))
    row = _row(uid)
    assert (row.managed, row.role, row.household_id) == (True, "member", home["home"])
    with SessionLocal() as s:
        assert "can't manage" in households.by_operator(s, s.get(User, uid))


def test_never_an_heir_and_closing_releases_all(home):  # noqa: F811
    uid, _ = _kid(home)
    with SessionLocal() as s:
        for n in ("eve", "ben"):
            s.delete(s.get(HouseholdMember, home[n]))
        s.commit()
        account_purge.purge(s, home["ana"])
        s.commit()
    assert _row(uid) is None and _signs_in()                    # nobody left: it closed
    assert "household_released" in _log(uid)


def test_closing_it_oneself_releases_them(home):  # noqa: F811
    uid, _ = _kid(home)
    assert not _err(_signed_in(home["ana"], mfa=False).post(PAGE + "/close"))
    assert _row(uid) is None and _signs_in() and "household_released" in _log(uid)


# ------------------------------------------------------------------ admins
def test_an_admin_gains_nothing_but_releasing(home):  # noqa: F811
    uid, _ = _kid(home)
    bid = _user("st-boss", admin=True)
    boss = _confirmed(bid, "st-boss")
    for what in ("link", "off", "on", "sign-out", "clear-step", "delete", "keep", "release"):
        assert boss.post(f"{ACCOUNTS}/{uid}/{what}").status_code == 404
    assert boss.get("/api/v1/me/household/accounts").status_code == 404
    page = boss.get("/users").text
    assert "Release from household" in page and "St family" not in page
    assert _signed_in(bid, mfa=False).post(f"/users/{uid}/release").headers[
        "location"].startswith("/account/confirm")
    assert _row(uid).managed
    assert "msg=" in boss.post(f"/users/{uid}/release").headers["location"]
    assert not _row(uid).managed and "released_from_household" in _log(uid)
    assert _err(boss.post(f"/users/{uid}/release")) and _err(boss.post(f"/users/{home['ben']}/release"))


@pytest.mark.parametrize("how", ["page", "cli", "sso"])
def test_admin_rights_release_it(home, how, monkeypatch):  # noqa: F811
    uid, kid = _kid(home)
    if how == "page":
        _signed_in(_user("st-boss", admin=True), mfa=False).post(f"/users/{uid}/admin")
    elif how == "cli":
        assert cli.main(["make-admin", "st-kid"]) == 0
    else:
        monkeypatch.setattr(settings, "oidc_admin_group", "bosses")
        _sso(monkeypatch, "st-none", groups=["bosses"])
        from app import oidc
        monkeypatch.setattr(oidc, "decode_id_token", lambda t: {
            "sub": "kid-sub", "preferred_username": "st-kid", "groups": ["bosses"]})
        _round_trip(kid, "/oidc/login?next=/account")
    assert _account(uid).is_admin and not _row(uid).managed
    with SessionLocal() as s:
        assert scope.managed_owner_ids(s, s.get(User, home["ana"])) == set()


# ------------------------------------------------------------------ what only a password did
def test_an_account_only_a_password_made_does_not_survive_the_step(home):  # noqa: F811
    """A thief with Ana's password makes an account; then Ana sets up a second step."""
    uid, thief = _kid(home)
    with SessionLocal() as s:
        u = s.get(User, uid)
        pat = oauth.create_pat(s, u, "st-t", mfa=False)[1]
        refresh = authn.create_refresh_token(s, u)
    key, _ = _enrol(home["ana"])
    assert thief.get("/account").status_code == 303
    assert _browser().get("/api/v1/auth/me", headers=_bearer(pat)).status_code == 401
    assert _browser().post("/api/v1/auth/refresh", json={"refresh": refresh}).status_code == 401
    r = _browser().post("/login", data={"username": "st-kid", "password": NEW_PW})
    assert r.status_code == 403 and "Ask them" in r.text
    assert _browser().post("/api/v1/auth/login", json={"username": "st-kid", "password": NEW_PW}
                           ).status_code == 403
    # Nor does closing the household, or releasing it, let it out.
    ana = _confirmed(home["ana"], "st-ana", key)
    assert _err(ana.post(f"{ACCOUNTS}/{uid}/release"))
    page, _ = _access(ana)
    assert "an account was made" in page
    assert not _err(ana.post(PAGE + "/close"))
    assert _row(uid) is None and _waits(uid) and not _signs_in()


@pytest.mark.parametrize("answer", ["ours", "not ours"])
def test_ana_says_whether_it_is_theirs(home, answer):  # noqa: F811
    uid, _ = _kid(home)
    key, _ = _enrol(home["ana"])
    weak = _signed_in(home["ana"], mfa=False)
    assert weak.post("/account/access", data={"remove": f"account:{uid}"}).status_code == 303
    ana = _signed_in(home["ana"], mfa=True)
    if answer == "ours":
        assert _all_right(ana).status_code == 303
        assert _signs_in() and _mark(uid).made_with == "step"
        return
    assert "Removed" in ana.post("/account/access", data={"remove": f"account:{uid}"}).text
    assert not _signs_in() and _mark(uid).made_with == "refused"
    assert "an account was made" not in _access(ana)[0]
    ana = _confirmed(home["ana"], "st-ana", key)
    assert _err(ana.post(f"{ACCOUNTS}/{uid}/link"))
    assert not _err(ana.post(f"{ACCOUNTS}/{uid}/delete", data={"confirm_username": "st-kid"}))


def test_a_link_only_a_password_made_does_not_survive_either(home):  # noqa: F811
    """Kit's account is right, but a thief with Ana's password makes a link and takes it."""
    uid, _ = _kid(home)
    with SessionLocal() as s:
        s.get(AccountMark, uid).made_with = s.get(AccountMark, uid).entered_with = "step"
        s.commit()
    thief = _confirmed(home["ana"], "st-ana")
    taken = _browser()
    _use(_secret(thief.post(f"{ACCOUNTS}/{uid}/link")), "thief's pw", c=taken)
    unused = _secret(thief.post(f"{ACCOUNTS}/{uid}/link"))        # hides nothing about the first
    key, _ = _enrol(home["ana"])
    assert taken.get("/account").status_code == 303 and not _signs_in(pw="thief's pw")
    assert _use(unused).status_code == 400
    # A new link from Ana's own session puts it right.
    ana = _confirmed(home["ana"], "st-ana", key)
    assert _use(_secret(ana.post(f"{ACCOUNTS}/{uid}/link")), "kit's own").status_code == 303
    assert _signs_in(pw="kit's own") and not _signs_in(pw="thief's pw")


def test_what_a_planted_manager_did_goes_with_them(home):  # noqa: F811
    """Made a manager with Ana's password, Eve has a second step of her own. Neither that
    nor Ana saying no makes hers sure."""
    uid, _ = _kid(home)
    own = _trip(uid)
    _signed_in(home["ana"], mfa=False).post(f"{PAGE}/members/{home['eve']}/manager")
    key, _ = _enrol(home["eve"])
    eve = _confirmed(home["eve"], "st-eve", key)
    _secret(_new(eve, "st-plant", "Plant st"))
    planted = _uid("st-plant")
    assert (_mark(planted).made_with, _mark(planted).made_under) == (None, home["ana"]) and eve.get(f"/trips/{own}").status_code == 200
    _enrol(home["ana"])
    assert eve.get(f"/trips/{own}").status_code == 404
    assert _new(eve, "st-plant2", "P").status_code == 403
    assert eve.post(f"{ACCOUNTS}/{uid}/off").status_code == 403
    with SessionLocal() as s:
        assert scope.looked_after(s, s.get(User, planted))[1]
    ana = _signed_in(home["ana"], mfa=True)
    ana.post("/account/access", data={"remove": f"manager:{home['eve']}"})
    with SessionLocal() as s:
        assert scope.looked_after(s, s.get(User, planted))[1]
        assert _mark(planted).made_by == home["eve"]


def test_it_waits_with_the_requirement_and_ends_with_it(home):  # noqa: F811
    uid, kid = _kid(home)
    code = _secret(_confirmed(home["ana"], "st-ana").post(f"{ACCOUNTS}/{uid}/link"))
    _require()
    assert _use(code).status_code == 400
    with SessionLocal() as s:
        assert scope.looked_after(s, s.get(User, uid)) == (True, True)
        second_step._put(s, second_step._REQUIRED, "0")
        s.commit()
        assert scope.looked_after(s, s.get(User, uid)) == (True, False)


def test_older_ones_do_not_wait(home):  # noqa: F811
    uid, _ = _kid(home)
    with SessionLocal() as s:
        m = s.get(AccountMark, uid)
        m.made_at = m.entered_at = second_step._now() - timedelta(days=31)
        s.commit()
    _enrol(home["ana"])
    assert _signs_in()


def test_one_made_with_the_step_waits_for_nobody(home):  # noqa: F811
    key, _ = _enrol(home["ana"])
    _kid(home, key=key)
    assert _signs_in() and _mark(_uid()).made_with == "step"


def test_once_there_is_a_step_a_password_makes_nothing(home):  # noqa: F811
    """Also not when the step itself was set up with only a password (SPEC-17 §3.1)."""
    uid, _ = _kid(home)
    key, _ = _enrol(home["ana"], proven=False)
    ana = _confirmed(home["ana"], "st-ana", key)
    assert _err(_new(ana, "st-kid2", "K")) and _err(ana.post(f"{ACCOUNTS}/{uid}/link"))
    assert _err(ana.post(f"{ACCOUNTS}/{uid}/clear-step"))


@pytest.mark.parametrize("how", ["own step", "required"])
def test_a_deletion_only_a_password_asked_for_does_not_go_on(home, how):  # noqa: F811
    uid, _ = _kid(home)
    _confirmed(home["ana"], "st-ana").post(f"{ACCOUNTS}/{uid}/delete",
                                          data={"confirm_username": "st-kid"})
    assert _account(uid).deletion_due_at
    if how == "own step":
        _enrol(home["ana"])
    else:
        with SessionLocal() as s:
            second_step.turn_on(s, s.get(User, _user("st-boss", admin=True)))
    assert _account(uid).deletion_due_at is None
    assert account_deletion.run_due(SessionLocal, now=second_step._now() + timedelta(days=8),
                                    mailbox=False) == 0 and _uid() == uid


def test_the_operator_naming_a_manager_says_nothing_about_accounts(home):  # noqa: F811
    uid, _ = _kid(home)
    _enrol(home["ana"])
    with SessionLocal() as s:
        assert households.by_operator(s, s.get(User, home["ana"])) == ""
    assert _waits(uid) and not _signs_in()


# ------------------------------------------------------------------ the marks are the account's
def _grown(ids):
    """Kit's own account, made and first opened long ago."""
    uid, kid = _kid(ids)
    with SessionLocal() as s:
        m = s.get(AccountMark, uid)
        m.made_at = m.entered_at = second_step._now() - timedelta(days=90)
        s.commit()
    return uid, kid


def _out(ids, how, uid, c):
    """The ways an account stops being managed, or a manager stops being there."""
    if how == "release":
        assert not _err(c.post(f"{ACCOUNTS}/{uid}/release"))
    elif how == "close":
        assert not _err(c.post(PAGE + "/close"))
    elif how == "admin releases":
        boss = _confirmed(_user("st-boss", admin=True), "st-boss")
        assert "msg=" in boss.post(f"/users/{uid}/release").headers["location"]
    elif how == "admin off and on":
        boss = _signed_in(_user("st-boss", admin=True), mfa=False)
        boss.post(f"/users/{uid}/active")
        boss.post(f"/users/{uid}/active")
    elif how == "manager left":
        c.post(f"{PAGE}/members/{ids['ben']}/manager")
        assert not _err(c.post(PAGE + "/leave"))
    elif how == "released and joined another":
        _out(ids, "release", uid, c)
        with SessionLocal() as s:
            s.delete(s.get(HouseholdMember, uid))
            s.commit()
            other = _user("st-other")
            households.create(s, s.get(User, other), "St others")
            s.add(HouseholdMember(user_id=uid, role="member", joined_with="step",
                                  household_id=s.get(HouseholdMember, other).household_id))
            s.commit()
    elif how == "unlinked":
        with SessionLocal() as s:
            authn.link_traveller(s, s.get(User, uid), None)
            s.commit()
    elif how == "own new password":
        k = _browser()
        k.post("/login", data={"username": "st-kid", "password": "thief's pw"})
        k.post("/account/password", data={"current_password": "thief's pw", "password": "thief's 2",
                                          "confirm": "thief's 2"})


WAYS = ["release", "close", "admin releases", "admin off and on", "manager left",
        "released and joined another", "unlinked", "own new password"]


@pytest.mark.parametrize("how", WAYS)
@pytest.mark.parametrize("stands", ["own step", "required"])
def test_a_thiefs_link_is_not_washed_out(home, how, stands):  # noqa: F811
    """With Ana's password: a link, a password chosen with it, and then the way out."""
    uid, _ = _grown(home)
    thief = _confirmed(home["ana"], "st-ana")
    taken = _browser()
    _use(_secret(thief.post(f"{ACCOUNTS}/{uid}/link")), "thief's pw", c=taken)
    _out(home, how, uid, thief)
    if stands == "own step":
        _enrol(home["ana"])
    else:
        _require()
    with SessionLocal() as s:
        u = s.get(User, uid)
        web = authn.issue_web_token(u, mfa=True)
        access = _bearer(authn.issue_access_token(u, mfa=True))
        pat = _bearer(oauth.create_pat(s, u, "st-t", mfa=True)[1])
    c = _browser()
    c.cookies.set(settings.auth_cookie_name, web)
    assert c.get("/account").status_code == 303
    for h in (access, pat):
        assert _browser().get("/api/v1/auth/me", headers=h).status_code == 401
    for pw in ("thief's pw", "thief's 2"):
        assert not _signs_in(pw=pw)
    if stands == "own step":                       # Ana is asked, wherever she and it are now
        assert "with a sign-in link" in _access(_signed_in(home["ana"], mfa=True))[0]


@pytest.mark.parametrize("how", ["release", "close"])
def test_an_account_a_thief_made_and_let_go_waits_too(home, how):  # noqa: F811
    thief = _confirmed(home["ana"], "st-ana")
    _use(_secret(_new(thief)), "thief's pw")
    uid = _uid()
    _out(home, how, uid, thief)
    assert _signs_in(pw="thief's pw")
    _enrol(home["ana"])
    r = _browser().post("/login", data={"username": "st-kid", "password": "thief's pw"})
    assert r.status_code == 403 and "Ask them" in r.text


def test_a_planted_managers_doing_stays_after_they_are_gone(home):  # noqa: F811
    uid, _ = _grown(home)
    ana = _signed_in(home["ana"], mfa=False)
    ana.post(f"{PAGE}/members/{home['eve']}/manager")
    key, _ = _enrol(home["eve"])
    eve = _confirmed(home["eve"], "st-eve", key)
    _use(_secret(eve.post(f"{ACCOUNTS}/{uid}/link")), "thief's pw")
    assert not _err(eve.post(f"{ACCOUNTS}/{uid}/release"))
    assert not _err(eve.post(PAGE + "/leave"))
    _enrol(home["ana"])
    assert not _signs_in(pw="thief's pw")
    # Eve's own word counts for nothing.
    eve = _signed_in(home["eve"], mfa=True)
    assert "sign-in link" not in _access(eve)[0]
    with SessionLocal() as s, pytest.raises(households.NotFound):
        managed_accounts.stand_by(s, s.get(User, home["eve"]), uid)
    assert _all_right(_signed_in(home["ana"], mfa=True)).status_code == 303 and not _waits(uid)


CHAIN = ("eve", "ben", "max")


def _planted_chain(ids, n):
    """With Ana's password Eve is made a manager; Eve makes Ben one, and Ben Max. Each has a
    second step of their own, and none of them is anybody Ana chose."""
    ids["max"] = _user("st-max")
    with SessionLocal() as s:
        s.add(HouseholdMember(user_id=ids["max"], household_id=ids["home"], role="member"))
        s.commit()
    by, key = "ana", None
    for who in CHAIN[:n]:
        c = _signed_in(ids[by], mfa=key is not None)
        assert not _err(c.post(f"{PAGE}/members/{ids[who]}/manager"))
        key, _ = _enrol(ids[who])
        by = who
    return by, key


@pytest.mark.parametrize("stands", ["own step", "required"])
@pytest.mark.parametrize("after", ["managed", "released", "released and gone"])
@pytest.mark.parametrize("n", [1, 2, 3])
def test_nobody_in_a_planted_chain_answers_for_the_thief(home, n, after, stands):  # noqa: F811
    """The last of the chain opens Kit's account with a link. Only Ana is asked."""
    uid, _ = _grown(home)
    last, key = _planted_chain(home, n)
    c = _confirmed(home[last], f"st-{last}", key)
    _use(_secret(c.post(f"{ACCOUNTS}/{uid}/link")), "thief's pw")
    if after != "managed":
        assert not _err(c.post(f"{ACCOUNTS}/{uid}/release"))
    if after == "released and gone":                # the closest to Ana goes last
        for who in reversed(CHAIN[:n]):
            assert not _err(_signed_in(home[who], mfa=True).post(PAGE + "/leave"))
    if stands == "required":
        _require()
    _enrol(home["ana"])
    assert _waits(uid) and not _signs_in(pw="thief's pw")
    for who in (*CHAIN, None):
        user_id = home.get(who) if who else _uid("st-kid")
        with SessionLocal() as s:
            u = s.get(User, user_id)
            assert managed_accounts.to_answer(s, u) == [], who
            for answer in (managed_accounts.stand_by, managed_accounts.take_back):
                with pytest.raises(households.NotFound):
                    answer(s, u, uid)
                s.rollback()
            # Nor for each other.
            for other in CHAIN[:n]:
                m = s.get(HouseholdMember, home[other])
                assert m is None or not households.answers_for(s, u, m)
    ana = _signed_in(home["ana"], mfa=True)
    assert "with a sign-in link" in _access(ana)[0]
    assert _all_right(ana).status_code == 303 and not _waits(uid)


def test_with_nobody_sure_left_only_an_admin_opens_it(home):  # noqa: F811
    """Ana's account is gone; the planted ones aren't asked in her place."""
    uid, _ = _grown(home)
    last, key = _planted_chain(home, 2)
    c = _confirmed(home[last], f"st-{last}", key)
    _use(_secret(c.post(f"{ACCOUNTS}/{uid}/link")), "thief's pw")
    c.post(f"{ACCOUNTS}/{uid}/release")
    _enrol(home["ana"])
    with SessionLocal() as s:
        account_purge.purge(s, home["ana"])
        s.commit()
        assert not any(managed_accounts.to_answer(s, s.get(User, home[w])) for w in CHAIN)
    assert _waits(uid)
    _opens_again(uid)


def test_people_and_logins_a_planted_manager_brought_are_not_theirs_to_vouch_for(home):  # noqa: F811
    _planted_chain(home, 2)
    with SessionLocal() as s:
        person = TravelerIdentity(display_name="Zed st", kind="guest", owner_id=home["ben"],
                                  household_id=home["home"], brought_by=home["ben"],
                                  brought_with="paused", brought_at=second_step._now())
        s.add(person)
        s.commit()
        for who, asked in (("ana", True), ("eve", False), ("ben", False)):
            got = [d["name"] for d in households.doubted(s, s.get(User, home[who]))]
            assert ("Zed st" in got) is asked, who
        with pytest.raises(households.NotFound):
            households.stand_by(s, s.get(User, home["ben"]), person.id)


def test_older_managers_answer_for_themselves_and_are_not_held(home):  # noqa: F811
    """Ben was made a manager with only a password, long ago (SPEC-17 §3.2: 30 days). What he
    does isn't held when Ana proves a step."""
    ana = _signed_in(home["ana"], mfa=False)
    ana.post(f"{PAGE}/members/{home['ben']}/manager")
    with SessionLocal() as s:
        s.get(HouseholdMember, home["ben"]).manager_at = second_step._now() - timedelta(days=60)
        s.commit()
    uid, _ = _kid(home, by="ben")
    _enrol(home["ana"])
    assert _signs_in() and not _waits(uid)


def _by_ben(ids, days):
    """Ana made Ben a manager with only a password `days` ago. With only his own, he makes an
    account, lets a member in, brings somebody in and approves a login."""
    _signed_in(ids["ana"], mfa=False).post(f"{PAGE}/members/{ids['ben']}/manager")
    with SessionLocal() as s:
        s.get(HouseholdMember, ids["ben"]).manager_at = second_step._now() - timedelta(days=days)
        s.commit()
    uid, _ = _kid(ids, by="ben")
    pal, login = _user("st-pal"), _user("st-login")
    now = second_step._now()
    with SessionLocal() as s:
        s.add(HouseholdMember(user_id=pal, household_id=ids["home"], role="member",
                              invited_by=ids["ben"]))
        person = TravelerIdentity(display_name="Zed st", kind="guest", owner_id=ids["ben"],
                                  household_id=ids["home"], brought_by=ids["ben"], brought_at=now)
        other = TravelerIdentity(display_name="Lou st", kind="guest", owner_id=login,
                                 brought_by=ids["ben"], brought_at=now)
        s.add_all([person, other])
        s.flush()
        s.get(User, login).traveler_id = other.id
        s.commit()
        return uid, pal, person.id, other.id


def _asked_of(user_id):
    with SessionLocal() as s:
        u = s.get(User, user_id)
        return ({a["id"] for a in managed_accounts.to_answer(s, u)}
                | {m.user_id for m in households.members_to_answer(s, u)}
                | {d["id"] for d in households.doubted(s, u)})


@pytest.mark.parametrize("ana", ["there", "left", "deleted"])
@pytest.mark.parametrize("days", [40, 10])
def test_a_manager_of_long_ago_answers_for_what_he_did_himself(home, days, ana):  # noqa: F811
    uid, pal, person, login = _by_ben(home, days)
    if ana == "left":
        assert not _err(_signed_in(home["ana"], mfa=False).post(PAGE + "/leave"))
    elif ana == "deleted":
        with SessionLocal() as s:
            account_purge.purge(s, home["ana"])
            s.commit()
    _enrol(home["ben"])
    assert _waits(uid)
    if days == 40:
        assert _asked_of(home["ben"]) == {uid, pal, person, login}
        if ana == "left":
            assert _asked_of(home["ana"]) == set()
        assert _all_right(_signed_in(home["ben"], mfa=True)).status_code == 303
        assert not _waits(uid) and _signs_in() and _row(pal).joined_with == "step"
        assert _asked_of(home["ben"]) == set()
    else:
        assert _asked_of(home["ben"]) == set()
        # A login is about Ben's own trips, so it isn't Ana's to answer for either.
        if ana != "deleted":
            assert _asked_of(home["ana"]) == ({uid, pal, person} if ana == "there" else {uid, person})


def test_but_not_for_what_a_manager_he_made_did(home):  # noqa: F811
    """Eve, planted 40 days ago, makes Ben a manager now, who opens Kit's account and lets
    somebody in. She answers for neither, nor for Ben."""
    uid, _ = _grown(home)
    _planted_chain(home, 1)
    with SessionLocal() as s:
        s.get(HouseholdMember, home["eve"]).manager_at = second_step._now() - timedelta(days=40)
        s.commit()
    assert not _err(_signed_in(home["eve"], mfa=True).post(f"{PAGE}/members/{home['ben']}/manager"))
    _use(_secret(_confirmed(home["ben"], "st-ben").post(f"{ACCOUNTS}/{uid}/link")), "thief's pw")
    pal = _user("st-pal")
    with SessionLocal() as s:
        s.add(HouseholdMember(user_id=pal, household_id=home["home"], role="member",
                              invited_by=home["ben"]))
        s.commit()
    _enrol(home["ben"])
    assert _waits(uid) and _mark(uid).entered_under == home["ana"]
    assert _asked_of(home["eve"]) == _asked_of(home["ben"]) == set()
    assert _asked_of(home["ana"]) == {uid, pal}
    with SessionLocal() as s:
        ben = s.get(HouseholdMember, home["ben"])
        assert not households.may_answer(s, s.get(User, home["eve"]), ben.manager_by, home["home"])


def test_an_account_made_by_one_that_waits_waits_with_it(home):  # noqa: F811
    """A thief makes an account with Ana's password, releases it, starts a household with it and
    makes another there, with a second step of its own."""
    thief = _confirmed(home["ana"], "st-ana")
    first = _browser()
    _use(_secret(_new(thief)), c=first)
    uid = _uid()
    thief.post(f"{ACCOUNTS}/{uid}/release")
    with SessionLocal() as s:
        s.delete(s.get(HouseholdMember, uid))
        s.commit()
    key, _ = _enrol(uid)
    c = _signed_in(uid, mfa=True)
    c.post("/account/confirm", data={"next": "/users", "password": NEW_PW, "code": _code(key)})
    assert not _err(c.post(PAGE + "/create", data={"name": "St thieves"}))
    _use(_secret(_new(c, "st-second", "Second st")))
    second = _uid("st-second")
    assert _mark(second).made_with == "step" and _signs_in("st-second")
    _enrol(home["ana"])
    assert _waits(second) and not _signs_in("st-second")
    # Deleting the one in between washes nothing out.
    with SessionLocal() as s:
        account_purge.purge(s, uid)
        s.commit()
    assert _waits(second)
    _opens_again(second, "st-second")


def test_a_new_link_after_somebody_elses_removes_what_was_connected(home):  # noqa: F811
    uid, _ = _grown(home)
    _use(_secret(_confirmed(home["ana"], "st-ana").post(f"{ACCOUNTS}/{uid}/link")), "thief's pw")
    with SessionLocal() as s:
        oauth.create_pat(s, s.get(User, uid), "st-t", mfa=False)
        s.add(UserIntegration(user_id=uid, kind="airtrail", base_url="https://x.example.test"))
        s.commit()
    key, _ = _enrol(home["ana"])
    code = _secret(_confirmed(home["ana"], "st-ana", key).post(f"{ACCOUNTS}/{uid}/link"))
    with SessionLocal() as s:
        assert s.query(UserIntegration).filter_by(user_id=uid).count() == 0
        assert s.query(PersonalApiToken).filter_by(user_id=uid, revoked_at=None).count() == 0
    kid = _browser()
    _use(code, "kit's own", c=kid)
    assert "AirTrail; 1 API token" in kid.get("/").text
    kid.post("/account/removed-read")
    assert "were removed from your account" not in kid.get("/").text


def test_all_right_covers_the_address_given_with_the_link(home):  # noqa: F811
    uid, kid = _kid(home)
    assert _account(uid).email_unproven_at is not None
    _enrol(home["ana"])
    _all_right(_signed_in(home["ana"], mfa=True))
    assert _account(uid).email_unproven_at is None


def test_but_not_one_changed_since(home):  # noqa: F811
    uid, kid = _kid(home)
    kid.post("/account/email", data={"email": "st-later@example.test", "current_password": NEW_PW})
    _enrol(home["ana"])
    _all_right(_signed_in(home["ana"], mfa=True))
    assert _account(uid).email == "st-later@example.test" and _account(uid).email_unproven_at


def test_a_managed_child_is_sent_to_a_manager_for_help(home, mail):  # noqa: F811
    uid, kid = _kid(home)
    assert "a manager of your household" in kid.get("/account").text
    assert "whoever runs your server" not in kid.get("/account").text
    _enrol(uid, proven=False)
    assert mail[-1][0] == "st-kid@example.test" and "tell a manager of your household" in mail[-1][2]
    c = _browser()
    c.post("/login", data={"username": "st-kid", "password": NEW_PW})
    assert "Ask a manager of your household" in " ".join(c.get("/second-step").text.split())
    key, _ = _enrol(home["ana"])
    _all_right(_signed_in(home["ana"], mfa=True))
    _require()
    c = _browser()
    c.post("/login", data={"username": "st-kid", "password": NEW_PW})
    page = " ".join(c.get("/second-step").text.split())
    assert "Ask a manager of your household" in page and "admin" not in page.split("<body", 1)[-1]


def test_not_me_gives_no_power_over_a_released_account(home, monkeypatch, mail):  # noqa: F811
    """Kit grew up and was released. Ana can close the account by saying it wasn't her, and
    can do nothing else with it: only an admin or the operator opens it."""
    uid, _ = _grown(home)
    trip = _trip(uid)
    ana = _confirmed(home["ana"], "st-ana")
    ana.post(f"{ACCOUNTS}/{uid}/release")
    with SessionLocal() as s:
        oauth.create_pat(s, s.get(User, uid), "st-t", mfa=False)
        s.add(UserIntegration(user_id=uid, kind="airtrail", base_url="https://x.example.test"))
        s.commit()
    key, _ = _enrol(home["ana"])
    ana = _confirmed(home["ana"], "st-ana", key)
    assert "only an admin can open it again" in _access(ana)[0]
    assert "Removed" in ana.post("/account/access", data={"remove": f"account:{uid}"}).text
    assert _mark(uid).released_with == "refused" and not _signs_in()
    with SessionLocal() as s:
        assert s.query(UserIntegration).filter_by(user_id=uid).count() == 0
        assert s.query(PersonalApiToken).filter_by(user_id=uid, revoked_at=None).count() == 0
        assert not scope.can_view_trip(s, s.get(User, home["ana"]), s.get(Trip, trip))
    for what in ("link", "on", "off", "keep", "clear-step"):
        assert ana.post(f"{ACCOUNTS}/{uid}/{what}").status_code == 404
    assert "st-kid" not in "".join(r["title"] for r in _items(home["ana"]) if r["kind"] == "account")
    # Resetting by mail changes the password and opens nothing.
    with SessionLocal() as s:
        reset = authn.create_reset_token(s, s.get(User, uid))
    _browser().post(f"/reset/{reset}", data={"password": "q", "confirm": "q"})
    assert not _signs_in(pw="q")
    _opens_again(uid)


def _items(uid):
    with SessionLocal() as s:
        return access_review.items(s, s.get(User, uid))


def _opens_again(uid, name="st-kid"):
    bid = _user("st-boss", admin=True)
    weak = _confirmed(bid, "st-boss")
    assert _err(weak.post(f"/users/{uid}/open-again"))                 # needs a proven step
    key, _ = _enrol(bid)
    boss = _confirmed(bid, "st-boss", key)
    assert "Open again" in boss.get("/users").text
    code = _secret(boss.post(f"/users/{uid}/open-again"))
    assert _account(uid).email is None and _account(uid).password_hash is None and _waits(uid)
    kid = _browser()
    assert _use(code, "kit's own", email="st-kit@example.test", c=kid).status_code == 303
    assert kid.get("/account").status_code == 200 and _signs_in(name, "kit's own")
    assert "account_opened_again" in _log(uid)
    assert _err(boss.post(f"/users/{uid}/open-again"))


def test_the_operator_opens_one_too(home, capsys):  # noqa: F811
    uid, _ = _kid(home)
    assert cli.main(["open-account", "st-kid"]) == 1
    _enrol(home["ana"])
    capsys.readouterr()
    assert cli.main(["open-account", "st-kid"]) == 0
    code = re.search(r"#(yhl_[\w-]+)", capsys.readouterr().out).group(1)
    assert not _row(uid).managed and _use(code, "kit's own").status_code == 303
    assert _signs_in(pw="kit's own")


def test_whoever_was_asked_is_gone(home):  # noqa: F811
    """Ana's account is deleted. The mark stays, and nobody else is asked."""
    uid, _ = _kid(home)
    _enrol(home["ana"])
    _signed_in(home["ana"], mfa=True).post(PAGE + "/close")
    with SessionLocal() as s:
        account_purge.purge(s, home["ana"])
        s.commit()
    assert _waits(uid) and _mark(uid).made_by is None
    assert not any(r["kind"] == "account" for who in ("ben", "eve") for r in _items(home[who]))
    _opens_again(uid)


def test_saying_no_to_a_link_leaves_the_child_to_a_sure_manager(home):  # noqa: F811
    uid, _ = _grown(home)
    thief = _confirmed(home["ana"], "st-ana")
    _use(_secret(thief.post(f"{ACCOUNTS}/{uid}/link")), "thief's pw")
    key, _ = _enrol(home["ana"])
    ana = _confirmed(home["ana"], "st-ana", key)
    ana.post("/account/access", data={"remove": f"account:{uid}"})
    assert _mark(uid).entered_with == "refused"
    assert _use(_secret(ana.post(f"{ACCOUNTS}/{uid}/link")), "kit's own").status_code == 303
    assert _signs_in(pw="kit's own")


def test_releasing_asks_the_account_to_sign_in_again(home):  # noqa: F811
    uid, kid = _kid(home)
    with SessionLocal() as s:
        pat = _bearer(oauth.create_pat(s, s.get(User, uid), "st-t", mfa=False)[1])
    _confirmed(home["ana"], "st-ana").post(f"{ACCOUNTS}/{uid}/release")
    assert kid.get("/account").status_code == 303
    assert _browser().get("/api/v1/auth/me", headers=pat).status_code == 401 and _signs_in()


# ------------------------------------------------------------------ addresses and mails
def test_sixty_tries_at_an_address_tell_nothing(home):  # noqa: F811
    """A manager with a link learns of no address whether somebody here has it."""
    code = _secret(_new(_confirmed(home["ana"], "st-ana")))
    said = set()
    for n in range(60):
        r = _use(code, "", email=("st-ben" if n % 2 else "st-nobody") + "@example.test")
        said.add((r.status_code, "already" in r.text or "used by" in r.text))
    assert said == {(400, False)}
    managed_accounts._uses._hits.clear()
    a = _use(code, email="st-ben@example.test")
    uid = _uid()
    assert _account(uid).email is None
    b = _use(_secret(_confirmed(home["ana"], "st-ana").post(f"{ACCOUNTS}/{uid}/link")),
             email="st-nobody@example.test")
    assert (a.status_code, a.headers["location"]) == (b.status_code, b.headers["location"])


def test_one_address_is_tried_few_times(home, monkeypatch):  # noqa: F811
    monkeypatch.setattr(managed_accounts, "MAX_ACCOUNTS", 20)
    ana = _confirmed(home["ana"], "st-ana")
    got = []
    for n in range(4):
        _use(_secret(_new(ana, f"st-kid{n}", f"Kid {n}")), email="st-ben@example.test")
        got.append(_account(_uid(f"st-kid{n}")).email)
    with SessionLocal() as s:
        s.get(User, home["ben"]).email = "st-moved@example.test"
        s.commit()
    _use(_secret(_new(ana, "st-kid9", "Kid 9")), email="st-ben@example.test")
    assert got == [None] * 4 and _account(_uid("st-kid9")).email is None


def test_what_a_manager_typed_gets_nothing_until_the_person_takes_it(home, mail):  # noqa: F811
    ana = _confirmed(home["ana"], "st-ana")
    code = _secret(_new(ana, email="st-typed@example.test"))
    uid = _uid()
    _browser().post("/forgot", data={"identifier": "st-kid"})
    _browser().post("/forgot", data={"identifier": "st-typed@example.test"})
    ana.post(f"{ACCOUNTS}/{uid}/off")
    ana.post(f"{ACCOUNTS}/{uid}/on")
    code = _secret(ana.post(f"{ACCOUNTS}/{uid}/link"))
    page = _browser().post(LINK, data={"code": code}).text
    assert "st-typed@" not in page and "s…@e….test" in page
    assert "st-typed@example.test" not in {to for to, *_ in mail}
    _use(code, typed="1")
    assert _account(uid).email == "st-typed@example.test" and _mark(uid).typed_email is None


def test_an_address_of_the_persons_is_not_shown_and_can_stay(home):  # noqa: F811
    uid, _ = _kid(home)
    with SessionLocal() as s:
        s.get(User, uid).email_unproven_at = None
        s.commit()
    code = _secret(_confirmed(home["ana"], "st-ana").post(f"{ACCOUNTS}/{uid}/link"))
    page = _browser().post(LINK, data={"code": code}).text
    assert "Keep the address on the account" in page and "example.test" not in page
    _use(code, "second pw", keep="1")
    assert _account(uid).email == "st-kid@example.test"


def test_thirty_deletes_and_cancels_are_few_mails(home, mail, monkeypatch):  # noqa: F811
    monkeypatch.setattr(account_deletion, "send_email", lambda *a: mail.append(a))
    uid, _ = _kid(home)
    ana = _confirmed(home["ana"], "st-ana")
    mail.clear()
    for _ in range(30):
        ana.post(f"{ACCOUNTS}/{uid}/delete", data={"confirm_username": "st-kid"})
        ana.post(f"{ACCOUNTS}/{uid}/keep")
        ana.post(f"{ACCOUNTS}/{uid}/off")
        ana.post(f"{ACCOUNTS}/{uid}/on")
        ana.post(f"{ACCOUNTS}/{uid}/sign-out")
    kids = [subject for to, subject, _ in mail if to == "st-kid@example.test"]
    assert sum("will be deleted" in s for s in kids) == 2 and len(kids) <= 9
    assert _account(uid).deletion_due_at is None and _account(uid).is_active


# ------------------------------------------------------------------ the small things
def test_a_child_turned_off_is_told_after_the_right_password(home):  # noqa: F811
    uid, _ = _kid(home)
    _signed_in(home["ana"], mfa=False).post(f"{ACCOUNTS}/{uid}/off")

    def says(pw):
        return _browser().post("/login", data={"username": "st-kid", "password": pw}).text
    assert "turned this account off" in says(NEW_PW) and "turned this account off" not in says("x")
    api = _browser().post("/api/v1/auth/login", json={"username": "st-kid", "password": NEW_PW})
    assert api.status_code == 403 and "manager" in api.json()["detail"]
    _signed_in(_user("st-boss", admin=True), mfa=False).post(f"/users/{uid}/active")
    _signed_in(_uid("st-boss"), mfa=False).post(f"/users/{uid}/active")       # now an admin's doing
    assert "turned this account off" not in says(NEW_PW)


def test_a_child_without_an_address_is_sent_to_a_manager_for_a_step(home):  # noqa: F811
    key, _ = _enrol(home["ana"])
    uid, _ = _kid(home, key=key)
    with SessionLocal() as s:
        s.get(User, uid).email = None
        s.commit()
    _require()
    kid = _browser()
    r = kid.post("/login", data={"username": "st-kid", "password": NEW_PW})
    assert "Ask a manager of your household" in kid.get(r.headers["location"]).text


def test_leaving_is_not_offered_to_a_managed_member(home):  # noqa: F811
    _, kid = _kid(home)
    page = kid.get(PAGE).text
    assert "/settings/household/leave" not in page and "can't leave by yourself" in page
    assert "/settings/household/leave" in _signed_in(home["ben"], mfa=False).get(PAGE).text


def test_signing_out_everywhere_keeps_this_browser(home):  # noqa: F811
    here, there = (_signed_in(home["ben"], mfa=False) for _ in range(2))
    assert "msg=" in here.post("/account/sign-out-everywhere").headers["location"]
    assert here.get("/account").status_code == 200 and there.get("/account").status_code == 303


# ------------------------------------------------------------------ sharing new trips (D-300)
def _shares(ids, who):
    with SessionLocal() as s:
        u = s.get(User, who)
        household_sharing.turn(s, u, True)


def _new_trip(owner):
    with SessionLocal() as s:
        t = Trip(name="St shared", owner_id=owner, start_date="2031-07-01", end_date="2031-07-05")
        s.add(t)
        s.commit()
        household_sharing.share_new(s, t)
        return t.id


def _viewers(trip):
    with SessionLocal() as s:
        return {u for (u,) in s.query(TripMember.user_id).filter_by(trip_id=trip)}


def test_a_managed_account_sees_what_the_household_shares(home, mail):  # noqa: F811
    _shares(home, home["ben"])
    mail.clear()
    uid, kid = _kid(home)
    assert any(to == "st-ben@example.test" and "Someone joined it" in b for to, _, b in mail)
    trip = _new_trip(home["ben"])
    assert uid in _viewers(trip) and kid.get(f"/trips/{trip}").status_code == 200


def test_one_only_a_password_made_gets_none_until_confirmed(home):  # noqa: F811
    _shares(home, home["ben"])
    uid, _ = _kid(home)
    before = _new_trip(home["ben"])
    _enrol(home["ana"])
    assert _row(uid).joined_with == "paused" and uid not in _viewers(_new_trip(home["ben"]))
    with SessionLocal() as s:
        assert not scope.can_view_trip(s, s.get(User, uid), s.get(Trip, before))
        # Asked about once, as an account.
        kinds = [r["kind"] for r in access_review.items(s, s.get(User, home["ana"]))
                 if r["key"].endswith(uid)]
    assert kinds == ["account"]
    ana = _signed_in(home["ana"], mfa=True)
    assert ana.post(f"{PAGE}/members/{uid}/belongs").status_code == 404
    _all_right(ana)
    assert _row(uid).joined_with == "step" and uid in _viewers(_new_trip(home["ben"]))
    with SessionLocal() as s:
        assert scope.can_view_trip(s, s.get(User, uid), s.get(Trip, before))


def test_turning_it_off_ends_its_sharing_both_ways(home):  # noqa: F811
    uid, _ = _kid(home)
    _shares(home, uid)
    _shares(home, home["ben"])
    theirs, bens = _new_trip(uid), _new_trip(home["ben"])
    assert home["ben"] in _viewers(theirs) and uid in _viewers(bens)
    ana = _signed_in(home["ana"], mfa=False)
    ana.post(f"{ACCOUNTS}/{uid}/off")
    assert _viewers(theirs) == set() and uid not in _viewers(bens)
    ana.post(f"{ACCOUNTS}/{uid}/on")
    assert _row(uid).shares_since is None and _viewers(_new_trip(uid)) == set()


# ------------------------------------------------------------------ the API, export, demo
def test_the_api_has_what_can_be_undone_and_no_more(home):  # noqa: F811
    uid, _ = _kid(home)
    api = "/api/v1/me/household/accounts"
    with SessionLocal() as s:
        u = s.get(User, home["ana"])
        app_token = _bearer(authn.issue_access_token(u))
        pat = _bearer(oauth.create_pat(s, u, "st-t", mfa=False)[1])
    c = _browser()
    got = c.get(api, headers=app_token).json()
    assert got["can_create"] and [(a["username"], a["active"], a["sign_in"]) for a in got["accounts"]
                                  ] == [("st-kid", True, "local")]
    assert c.post(f"{api}/{uid}/off", headers=app_token).json()["accounts"][0]["can_turn_on"]
    assert c.post(f"{api}/{uid}/on", headers=app_token).json()["accounts"][0]["active"]
    assert c.post(f"{api}/{uid}/sign-out", headers=app_token).status_code == 200
    assert c.post(f"{api}/{home['ben']}/off", headers=app_token).status_code == 404
    assert c.get(api, headers=pat).status_code == 403               # a script or an assistant
    assert c.post(f"{api}/{uid}/off", headers=pat).status_code == 403
    assert _signed_in(home["ben"], mfa=False).get(api).status_code == 403
    for method, path in (("post", api), ("post", f"{api}/{uid}/link"), ("delete", f"{api}/{uid}"),
                         ("post", f"{api}/{uid}/release")):
        assert getattr(c, method)(path, headers=app_token).status_code in (404, 405)


def test_the_persons_archive_says_so_and_reads_true_by_whom(home):  # noqa: F811
    uid, _ = _kid(home)
    _signed_in(home["ana"], mfa=False).post(f"{ACCOUNTS}/{uid}/sign-out")
    with SessionLocal() as s:
        doc = archive.account_section(s, s.get(User, uid))
        assert doc["household"] == {"name": "St family", "role": "member", "managed": True}
        assert {e["by"] for e in doc["account_log"] if e["action"] == "household_signed_out"
                } == {"a household manager"}
        assert archive.account_section(s, s.get(User, home["ana"]))["household"]["managed"] is False


def test_a_demo_server_has_none(home, monkeypatch):  # noqa: F811
    from app import capabilities
    assert "household_accounts" in capabilities.current()
    monkeypatch.setattr(settings, "demo_mode", True)
    assert "household_accounts" not in capabilities.current()
    assert demo.is_closed(LINK) and demo.refuses("POST", ACCOUNTS)


def test_the_review_page_counts_accounts_among_what_was_done_lately(home):  # noqa: F811
    _kid(home)
    with SessionLocal() as s:
        rows = access_review.items(s, s.get(User, home["ana"]))
    assert [r["title"] for r in rows if r["kind"] == "done" and "to manage" in r["about"]] == ["st-kid"]
