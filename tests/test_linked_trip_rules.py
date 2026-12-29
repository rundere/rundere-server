"""SPEC-14 §6.2: nobody can change a linked trip here, the person whose copy it is
included, and nobody else can see it. Asked of every page, API route and MCP tool there is.

The accounts and the way to ask are tests/test_two_accounts.py's. A new route or tool that
says yes to a linked trip fails here until it is listed in `ALLOWED` with a reason, and one
that changes the copy fails whatever it answers. The second walk opens everything a person
can open on a linked trip and fails if this server asks any other server anything: the words
and links in a copy were written elsewhere. All data is invented."""
import json
import re
import socket
import threading
import time
from types import SimpleNamespace

import pytest

from test_two_accounts import (_ask, _body, _operations, _rows, _takes_an_id,
                               world)   # noqa: F401 - `world` is a fixture

from app import authn, db, models as m, oauth, scope
from app.config import settings

# What a person may do with a linked trip, and nothing else.
ALLOWED = {
    # Leaving, refreshing and confirming the server: tests/test_linked_trips.py.
    ("post", "/trips/{trip_id}/leave"): "leave it",
    ("post", "/trips/{trip_id}/linked/refresh"): "ask its host for changes",
    ("post", "/trips/{trip_id}/linked/confirm"): "the host's new id",
    # A journal entry is the person's own and only points at the trip (§6.2).
    ("post", "/journal"): "write about it",
    ("post", "/journal/{entry_id}/attach"): "file an entry under it",
    ("post", "/journal/{entry_id}/duplicate"): "copy an entry filed under it",
    ("post", "/api/v1/journal"): "write about it",
    ("patch", "/api/v1/journal/{entry_id}"): "edit an entry filed under it",
    ("post", "/api/v1/journal/{entry_id}/duplicate"): "copy an entry filed under it",
}
ALLOWED_TOOLS = {"create_journal_entry", "attach_journal_entry", "update_journal_entry",
                 "duplicate_journal_entry"}
# SPEC-14 §9: on a copy whose host takes a traveller's changes, these ask the host. Here it
# can't be reached, so they may answer what they like, and still change nothing.
_ITEM, _API = "/trips/{trip_id}/activity", "/api/v1/trips/{trip_id}/activities"
THROUGH_HOST = {
    ("post", _ITEM), *(("post", f"{_ITEM}/{{activity_id}}{x}") for x in (
        "", "/cancel", "/restore", "/move", "/lock", "/unlock", "/proposal/withdraw")),
    ("post", _API), ("patch", f"{_API}/{{activity_id}}"),
    ("put", f"{_API}/{{activity_id}}/proposal"), ("delete", f"{_API}/{{activity_id}}/proposal"),
    ("post", f"{_API}/{{activity_id}}/lock"), ("post", f"{_API}/{{activity_id}}/unlock")}
# D-297: a traveller's own Discover and packing. As a viewer they are refused like the rest.
_T, _A = "/trips/{trip_id}", "/api/v1/trips/{trip_id}"
OWN = {
    *(("post", f"{_T}{x}") for x in (
        "/derived-locations/toggle", "/derived-locations/mine", "/discover", "/pack",
        "/pack/templates/add", "/pack/templates/remove", "/pack/bags/add", "/pack/bags/remove",
        "/pack-item/add")),
    ("post", f"{_A}/discover"), ("put", f"{_A}/discover/places/{{place_key}}"),
    ("post", f"{_A}/findings"), ("post", f"{_A}/packing/generate"),
    ("put", f"{_A}/packing/bags"), ("put", f"{_A}/packing/templates"),
    ("post", f"{_A}/packing-items")}
OWN_TOOLS = {"save_research", "save_city_guide", "save_phrases", "save_safety",
             "generate_packing", "add_packing_item", "set_discovery_place"}
OWN_ROWS = {"discovery_runs", "discovery_findings", "discovery_items", "discovery_exclusions",
            "packing_plans", "packing_items",
            # Picked for a capture in review, which sends nothing (tests/test_linked_filing.py).
            "travel_items"}
MAY_POINT_AT_IT = {"journal_entries"}


@pytest.fixture(params=["viewer", "traveller"])
def linked(world, request, monkeypatch):   # noqa: F811
    """Ana, with the ids of the trip she joined where her own trip's were. Once as a viewer,
    and once as a traveller whose changes the host takes (§9)."""
    people, client, engine = world
    ana = people["ana"]
    with db.SessionLocal() as s:
        # Someone else who manages her household sees no more than a stranger (SPEC-16).
        s.query(m.HouseholdMember).filter_by(user_id=ana.ids["member_id"]).update(
            {"role": "manager"})
        if request.param == "traveller":
            _takes_changes(s, ana, monkeypatch)
        else:                                         # the walk before may have been the other
            s.query(m.LinkedTrip).filter_by(trip_id=ana.joined["trip_id"]).update(
                {"role": "viewer", "editing": False})
        # A walk before this one may have closed her household or taken her out of it.
        if s.get(m.HouseholdMember, ana.user.id) is None:
            home = m.Household(name="again")
            s.add(home)
            s.flush()
            s.add(m.HouseholdMember(user_id=ana.user.id, household_id=home.id, role="manager"))
        else:
            s.get(m.HouseholdMember, ana.user.id).role = "manager"
        s.commit()
        manager = SimpleNamespace(user=s.get(m.User, ana.ids["member_id"]))
    asked_about = SimpleNamespace(**{**vars(ana), "ids": {**ana.ids, **ana.joined}})
    return SimpleNamespace(editable=request.param == "traveller", ana=ana, about=asked_about, client=client, engine=engine,
                           others={"stranger": people["ben"], "admin": people["root"],
                                   "household manager": manager})


def _takes_changes(s, ana, monkeypatch):
    """The host is at an address that never answers."""
    from app import linked_trips, secretbox
    for name, value in (("links_join", True), ("secrets_key", "ab" * 32), ("secrets_keys", ""),
                        ("secrets_key_file", ""), ("integration_allowed_hosts", "127.0.0.1:9")):
        monkeypatch.setattr(settings, name, value)
    link = s.query(m.LinkedTrip).filter_by(trip_id=ana.joined["trip_id"]).one()
    link.role, link.editing, link.state = "traveller", True, linked_trips.OK
    link.host_url = "http://127.0.0.1:9"
    link.credential_ct = secretbox.encrypt("example", linked_trips._aad(link))
    s.query(m.Origin).filter_by(local_id=ana.joined["activity_id"]).delete()
    s.add(m.Origin(user_id=link.user_id, via=linked_trips.VIA, server_id=link.host_server_id,
                   kind="activity", origin_id="ref-one", version="0" * 32,
                   local_id=ana.joined["activity_id"]))


def _copy(engine, joined, *, own=False):
    """Every row that is the copy's, or points at it from anywhere. `own`: but the person's
    own Discover and packing."""
    ids = {joined["trip_id"], joined["activity_id"]}
    return {key: json.dumps(row, default=str, sort_keys=True)
            for key, row in _rows(engine).items() if key[0] not in MAY_POINT_AT_IT
            and not (own and key[0] in OWN_ROWS)
            and key[0] != "linked_trips"         # when it was last asked, and what it said
            and (ids & {str(v) for v in row.values()}
                 or key[0] == "traveler_identities" and row["link_id"])}


def _names_a_trip(path, op, about):
    """Does this operation take the trip, or something on it, anywhere?"""
    if re.search(r"{(trip_id|activity_id)}", path):
        return True
    names = {q["name"] for q in op.get("parameters", [])}
    for c in op.get("requestBody", {}).get("content", {}).values():
        names |= _body(c["schema"], about, path).keys()
    return bool(names & {"trip_id", "trip", "activity_id"})


def test_no_route_changes_a_linked_trip(linked):
    before, bad, asked, sent = _copy(linked.engine, linked.about.joined, own=linked.editable), [], 0, set()
    planned = set()
    assert before
    # These end her place in the household: after the routes that need it.
    last = re.compile(r"/settings/household/(close|leave|step-down)|/members/")
    for method, path, op in sorted(_operations(), key=lambda o: bool(last.search(o[1]))):
        if method == "get" or path.startswith(("/users", "/account", "/logout")):
            continue
        if re.search(r"{\w+}", path) and not _takes_an_id(path, linked.about):
            continue                                  # /reset/{token}
        said_yes = (method, path) in ALLOWED
        if said_yes and "/trips/{trip_id}/" in path:
            continue
        asked += 1
        its_person = (path not in SAME_FOR_ANY_PERSON and "/household/people/" in path
                      or path.startswith("/api/")
                      and "for" in {q["name"] for q in op.get("parameters", [])})
        if its_person:                # or the 404 would only say that she isn't in a household
            with db.SessionLocal() as s:
                assert scope.is_household_manager(s, s.get(m.User, linked.ana.user.id)), path
        r = _ask(linked.client, linked.ana, method, path, op, linked.about, linked.about.ids)
        now = _copy(linked.engine, linked.about.joined, own=linked.editable)
        if now != before:
            bad.append(f"{method} {path} ({r.status_code}) changed the copy: "
                       f"{sorted(k[0] for k in now.keys() ^ before.keys()) or 'in place'}")
            before = now
        if linked.editable and (method, path) in THROUGH_HOST:
            sent.add((method, path)) if r.status_code != 403 else None
        elif linked.editable and (method, path) in OWN:
            planned.add((method, path)) if r.status_code < 500 and r.status_code != 403 else None
        elif "{trip_id}" in path and r.status_code not in (403, 404):
            bad.append(f"{method} {path} answered {r.status_code}: refuse it, or list it in "
                       "ALLOWED with the reason")
        elif its_person and r.status_code != 404:
            bad.append(f"{method} {path} answered {r.status_code} for one of its people")
        elif _names_a_trip(path, op, linked.about) and not said_yes and r.status_code >= 500:
            bad.append(f"{method} {path}: {r.status_code} {r.text[:200]}")
    assert asked > 100
    assert sent == (THROUGH_HOST if linked.editable else set())
    assert planned == (OWN if linked.editable else set())
    assert not bad, "\n".join(bad)


def test_the_list_of_exceptions_is_current():
    there = {(method, path) for method, path, _ in _operations()}
    assert not (set(ALLOWED) | THROUGH_HOST | OWN) - there


@pytest.mark.parametrize("who", ["stranger", "admin", "household manager"])
def test_nobody_else_finds_it(linked, who):
    me, bad = linked.others[who], []
    before = _copy(linked.engine, linked.about.joined, own=linked.editable)
    hidden = {linked.ana.mark + " joined", linked.ana.mark + " bistro", linked.ana.mark + " host",
              f"{linked.ana.name}-host.example.test"}
    for method, path, op in _operations():
        if method != "get" and "{trip_id}" not in path:
            continue
        if re.search(r"{\w+}", path) and not _takes_an_id(path, linked.about):
            continue                                  # /reset/{token}, a kit, a theme
        r = _ask(linked.client, me, method, path, op, linked.about, linked.about.ids)
        if "{trip_id}" in path and r.status_code != 404 and (
                (method, path) not in SAME_FOR_ANY_ID):
            bad.append(f"{method} {path} answered {r.status_code}")
        if found := [x for x in hidden if x in r.text]:
            bad.append(f"{method} {path} ({r.status_code}) shows {found}")
    if _copy(linked.engine, linked.about.joined, own=linked.editable) != before:
        bad.append("the copy changed")
    assert not bad, "\n".join(bad)


# A blank form, an "off" notice, and deletes that go back to the list whether or not there
# was anything to delete: the same answer about whatever trip, so it tells nobody anything.
SAME_FOR_ANY_ID = {("get", "/trips/{trip_id}/activity/fields"),
                   ("get", "/trips/{trip_id}/adventurelog"),
                   ("post", "/trips/{trip_id}/delete"),
                   ("post", "/trips/{trip_id}/activity/{activity_id}/delete")}


# The walk sends no name, which is refused before anyone is looked up. Asked with one in
# test_its_people_enter_no_household_claim_or_archive.
SAME_FOR_ANY_PERSON = {"/settings/household/people/{person_id}/rename"}


def _tools(client, user):
    with db.SessionLocal() as s:
        token = oauth.create_pat(s, s.get(m.User, user.id), "linked trips")[1]

    def rpc(method, params):
        r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method,
                                      "params": params},
                        headers={"accept": "application/json, text/event-stream",
                                 "mcp-protocol-version": "2025-06-18",
                                 "authorization": f"Bearer {token}"})
        return r.json()["result"]
    return rpc


def test_no_agent_tool_changes_one_or_finds_anothers(linked):
    bad, joined = [], linked.about.joined
    before = _copy(linked.engine, joined, own=linked.editable)
    for who, person in {"ana": linked.ana, **linked.others}.items():
        rpc, tried = _tools(linked.client, person.user), 0
        for tool in rpc("tools/list", {})["tools"]:
            name, takes = tool["name"], tool["inputSchema"]
            if not {"trip_id", "activity_id"} & takes.get("properties", {}).keys():
                continue
            tried += 1
            args = _body(takes, linked.about, name, takes.get("$defs"))
            out = rpc("tools/call", {"name": name, "arguments": args})
            now = _copy(linked.engine, joined, own=linked.editable)
            if now != before:
                bad.append(f"{name} as {who} changed the copy")
                before = now
            reads = name.startswith(("get_", "list_"))
            if who != "ana" and linked.ana.mark in json.dumps(out):
                bad.append(f"{name} shows it to the {who}")
            elif (who == "ana" and not reads and name not in ALLOWED_TOOLS
                  and not (linked.editable and name in OWN_TOOLS)
                  and not out.get("isError")):
                bad.append(f"{name} said yes: {json.dumps(out)[:200]}")
        assert tried > 15
    assert not bad, "\n".join(bad)


def test_every_answer_to_an_agent_says_whose_words_they_are(linked):
    """SPEC-14 §7. Every tool that reads is asked; the ones whose answer holds a word of
    the copy have to say that another server wrote it."""
    rpc, bad, held = _tools(linked.client, linked.ana.user), [], set()
    words = [f"{linked.ana.mark} {w}" for w in ("joined trip", "bistro", "host", "hosted cost")]
    for tool in rpc("tools/list", {})["tools"]:
        name, takes = tool["name"], tool["inputSchema"]
        if not name.startswith(("get_", "list_", "dashboard")):
            continue
        out = json.dumps(rpc("tools/call", {"name": name, "arguments": _body(
            takes, linked.about, name, takes.get("$defs"))}))
        if any(w in out for w in words):
            held.add(name)
            if "from_another_server" not in out:
                bad.append(name)
    assert held >= {"list_trips", "get_trip", "list_trip_travelers"}
    assert ("list_expenses" in held) == linked.editable              # D-298
    assert not bad, bad
    # On their own trip, what somebody changed from another server is; without that, nothing.
    own = rpc("tools/call", {"name": "get_trip", "arguments": {"trip_id": linked.ana.trip_id}})
    assert "written_by_others" in json.dumps(own)
    assert "another_server" not in json.dumps(own)          # who has a link is the owner's
    with db.SessionLocal() as s:
        edit = s.query(m.TripLinkEdit).filter_by(trip_id=linked.ana.trip_id).one()
        edit.activity_id, item = "none", edit.activity_id
        s.commit()
    own = rpc("tools/call", {"name": "get_trip", "arguments": {"trip_id": linked.ana.trip_id}})
    with db.SessionLocal() as s:
        s.query(m.TripLinkEdit).filter_by(trip_id=linked.ana.trip_id).update({"activity_id": item})
        s.commit()
    assert "written_by_others" not in json.dumps(own)


def test_opening_one_asks_no_other_server_anything(linked, monkeypatch):
    """Every page, API answer and tool that reads the trip, with every service this server
    can use set up. A map link in the copy, an address and its text go nowhere."""
    calls, inside = [], threading.local()

    def refuse(*a, **k):
        import traceback
        where = [f"{f.filename.rsplit('/', 1)[-1]}:{f.lineno}" for f in traceback.extract_stack()
                 if "/app/" in f.filename or "/resolve/" in f.filename or "/discover/" in f.filename]
        calls.append((getattr(inside, "path", threading.current_thread().name), where[-3:]))
        raise OSError("no network in this test")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    for name, value in (("photon_url", "https://photon.example.test"),
                        ("valhalla_url", "https://routes.example.test"),
                        ("searxng_url", "https://search.example.test"),
                        ("ai_enabled", True), ("ai_url", "https://ai.example.test"),
                        ("ai_model", "test"), ("map_tile_url", "")):
        if hasattr(settings, name):
            monkeypatch.setattr(settings, name, value)
    from app import trip_themes
    trip_themes.forget()
    with db.SessionLocal() as s:                      # the joined trip is the next one
        me = s.get(m.User, linked.ana.user.id)
        me.ui_theme, kept = "next-trip", me.ui_theme
        s.query(m.Trip).filter(m.Trip.owner_id == me.id, m.Trip.source != "linked").update(
            {"start_date": None})
        s.commit()
    try:
        bad, opened = [], 0
        for method, path, op in _operations():
            if method != "get":
                continue
            takes = _takes_an_id(path, linked.about)
            if takes and not re.search(r"{(trip_id|activity_id)}", path):
                continue
            if not takes and (re.search(r"{\w+}", path) or not path.startswith(
                    ("/trips", "/api/v1/trips", "/api/v1/dashboard", "/journal", "/inbox"))
                    and path != "/"):
                continue
            inside.path, opened = path, opened + 1
            r = _ask(linked.client, linked.ana, "get", path, op, linked.about, linked.about.ids)
            if r.status_code >= 500:
                bad.append(f"{path}: {r.status_code}")
        rpc = _tools(linked.client, linked.ana.user)
        for name in ("get_trip", "list_trip_travelers", "list_discovery_places"):
            rpc("tools/call", {"name": name,
                               "arguments": {"trip_id": linked.about.joined["trip_id"]}})
        home = json.dumps(rpc("tools/call", {"name": "dashboard", "arguments": {}}))
        assert f"{linked.ana.mark} joined trip" in home and "from_another_server" in home
        until = time.monotonic() + 5
        while time.monotonic() < until and any(t.name == "trip-theme"
                                               for t in threading.enumerate()):
            time.sleep(0.05)
        assert opened > 15
        assert not bad and not calls, "\n".join([*bad, *map(str, calls)])
    finally:
        with db.SessionLocal() as s:
            s.get(m.User, linked.ana.user.id).ui_theme = kept
            s.query(m.Trip).filter(m.Trip.id == linked.ana.trip_id).update(
                {"start_date": "2031-03-01"})
            s.commit()


def test_the_jobs_that_look_places_up_leave_it_alone(linked):
    from app.trips import geo
    joined = linked.about.joined
    with db.SessionLocal() as s:
        assert joined["activity_id"] not in {a.id for a in geo._own_activities(s)}


def test_its_people_are_in_no_picker_or_match(linked):
    """The names on a linked trip belong to nobody here (§6.1)."""
    from app import acting, accounts_routes, resolving
    host, name = linked.about.joined["traveler_id"], f"{linked.ana.mark} host"
    with db.SessionLocal() as s:
        for person in (linked.ana, linked.others["admin"]):
            user = s.get(m.User, person.user.id)
            assert host not in scope.visible_traveler_ids(s, user)
            assert str(host) not in {i.id for i in resolving.load_identities(
                s, user.id, scoped=True, household=True)}
            assert host not in {t.id for t in acting.eligible_travelers(s, user)}
        assert str(host) not in {i.id for i in resolving.load_identities(s)}
        assert host not in {t.id for t in accounts_routes._travelers(s)}
        assert accounts_routes._named_traveler(s, name) is None
        for unknown in (host, 2**30):                 # the same answer for both
            with pytest.raises(authn.InHousehold):
                authn.resolve_traveler(s, traveler_id=unknown, new_name=None)
        # Another server's names must not show an account here, or be shown one.
        assert linked.ana.user.id not in {u.id for u in s.query(m.User).filter(
            scope.known_account_filter(s, s.get(m.User, linked.others["stranger"].user.id)))}


def test_its_people_enter_no_household_claim_or_archive(linked):
    """SPEC-16 §6: nor do they take a name from one of the person's own people."""
    from app import accounts_routes, archive, households
    host, name = linked.about.joined["traveler_id"], f"{linked.ana.mark} host"
    with db.SessionLocal() as s:
        ana, admin = (s.get(m.User, p.user.id) for p in (linked.ana, linked.others["admin"]))
        assert host not in {t.id for t in households.can_bring(s, ana)}
        with pytest.raises(households.NotFound):
            households.rename_person(s, ana, host, "Changed")
        s.rollback()
        assert name not in {p["name"] for p in archive.people_section(s, ana)["people"]}
        child = s.get(m.TravelerIdentity, linked.ana.ids["person_id"])
        child.display_name = name
        assert households._free_name(s, child, ana.id) == name
        s.rollback()
        # An id SQLite gave out again, on an old request to be linked.
        ana.requested_traveler_id, ana.link_requested_at = host, m._now()
        s.flush()
        assert accounts_routes._asked_admins(s, ana) is None
        s.rollback()
        with pytest.raises(authn.InHousehold):
            authn.link_traveller(s, admin, host)
        s.rollback()
        with pytest.raises(authn.InHousehold):
            authn.create_user(s, "hostile-host", "a long password", traveler_id=host)
        s.rollback()


def test_a_child_can_have_a_name_from_a_linked_trip(linked):
    name = f"{linked.ana.mark} host"
    head = {"Cookie": f"{settings.auth_cookie_name}={authn.issue_web_token(linked.ana.user)}"}
    r = linked.client.post("/settings/household/people", data={"name": name}, headers=head)
    assert "msg=" in r.headers["location"]
    with db.SessionLocal() as s:
        new = s.query(m.TravelerIdentity).filter_by(display_name=name, link_id=None).one()
        assert new.household_id
        s.delete(new)
        s.commit()


def test_the_admin_tables_show_none_of_it(linked):
    """Every table under /admin: its list, search, export, form and look-ups, and the
    addresses that take an id, asked for each row of the copy."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.admin import mount_admin
    # app.main's own admin reads the database it was started with, not this test's.
    server = FastAPI()
    mount_admin(server, linked.engine)
    web = TestClient(server, raise_server_exceptions=False, follow_redirects=False)
    before, bad = _copy(linked.engine, linked.about.joined, own=linked.editable), []
    joined, mark = linked.about.joined, linked.ana.mark
    with db.SessionLocal() as s:
        link = s.query(m.LinkedTrip.id).filter_by(trip_id=joined["trip_id"]).scalar()
    hidden = [f"{mark} joined", f"{mark} bistro", f"{mark} host",
              f"{linked.ana.name}-host.example.test"]

    def ask(method, path, **kw):
        r = web.request(method, path, **kw)
        if found := [x for x in hidden if x in r.text]:
            bad.append(f"{method} {path} ({r.status_code}) shows {found}")
        return r
    home = ask("get", "/admin/")
    tables = sorted(set(re.findall(r"/admin/([a-z-]+)/list", home.text)))
    assert home.status_code == 200 and "traveler-identity" in tables and len(tables) >= 5
    guest = linked.ana.ids["traveler_id"]                     # one of this server's own opens
    assert ask("get", f"/admin/traveler-identity/details/{guest}").status_code == 200
    for table in tables:
        for path in ("list?pageSize=1000", f"list?search={mark}", "create", "export/csv",
                     "export/json", f"ajax/lookup?name=owner&term={mark}"):
            ask("get", f"/admin/{table}/{path}")
        for pk in (joined["traveler_id"], joined["trip_id"], joined["activity_id"], link):
            for path in (f"details/{pk}", f"edit/{pk}", f"{pk}/display_name/download/",
                         f"{pk}/display_name/preview/"):
                if (r := ask("get", f"/admin/{table}/{path}")).status_code == 200:
                    bad.append(f"/admin/{table}/{path} opened")
            ask("post", f"/admin/{table}/edit/{pk}", data={"display_name": "H", "kind": "guest"})
            for method in ("delete", "post"):
                ask(method, f"/admin/{table}/delete?pks={pk}")
    if _copy(linked.engine, joined, own=linked.editable) != before:
        bad.append("the copy changed")
    assert not bad, "\n".join(bad)


def test_with_sign_in_off_it_still_cannot_be_changed(linked, monkeypatch):
    monkeypatch.setattr(settings, "auth_required", False)
    with db.SessionLocal() as s:
        trip = s.get(m.Trip, linked.about.joined["trip_id"])
        assert scope.trip_role(s, None, trip) == "viewer"
        assert not scope.can_edit_trip(s, None, trip) and not scope.can_manage_trip(s, None, trip)
        assert trip.id not in {t.id for t in s.query(m.Trip).filter(
            scope.filing_trip_filter(s, None))}


def test_a_copy_without_its_link_is_nobodys_to_change(linked):
    """`source` decides, so a lost row in linked_trips opens nothing."""
    with db.SessionLocal() as s:
        trip = s.get(m.Trip, linked.about.joined["trip_id"])
        s.query(m.LinkedTrip).filter_by(trip_id=trip.id).delete()
        trip.owner_id = None                          # drift: an ownerless copy
        s.flush()
        for who in (linked.ana, linked.others["admin"]):
            assert scope.trip_role(s, s.get(m.User, who.user.id), trip) is None
        s.rollback()
