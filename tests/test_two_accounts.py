"""SPEC-14 §12 step 1: two unrelated accounts on one server never see or touch
each other's data, through any page, API route or MCP tool.

Ana and Ben (and an admin) hold the same bookings, on the same dates, under the
same passenger name, with a row in every table that holds people's data. Then
Ben, and the admin (D-211), ask for everything:

- their own pages and lists, which must hold nothing of Ana's;
- every route and tool that takes an id, given Ana's ids: refused, nothing of
  hers in the answer, and not one of her rows changed;
- Ana's child rows (an activity, an expense…) through their *own* trip.

Routes and tools are read from the app, so a new one is covered the day it's
added. One that takes an id this file doesn't know fails until it is taught.
All data is invented."""
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sqlalchemy = pytest.importorskip("sqlalchemy")
pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from app import authn, db, integrations, models as m, oauth, ownership, scope  # noqa: E402
from app.committing import commit_pending  # noqa: E402
from app.config import settings  # noqa: E402
from app.main import app  # noqa: E402
from app.resolving import resolve_pending  # noqa: E402

NOW = datetime.now(timezone.utc)
SPAN = ("2031-03-01", "2031-03-20")
PASSENGER = "Robin Tester"                       # both bookings name the same person
PLACE = "PT:Lisbon"


def _time(local, precision="datetime"):
    return {"local": local, "precision": precision, "origin": "document"}


FLIGHT = {"item_type": "flight", "booking_status": "confirmed", "booking_reference": "SAME02",
          "travelers": [{"raw_name": PASSENGER}],
          "flight": {"flight_number": "101", "marketing_carrier": {"name": "Test Air", "iata": "TA"},
                     "departure": {"place": {"raw": "YYZ", "iata": "YYZ"},
                                   "time": _time("2031-03-01T21:00")},
                     "arrival": {"place": {"raw": "LIS", "iata": "LIS"},
                                 "time": _time("2031-03-02T09:30")}}}
HOTEL = {"item_type": "lodging", "booking_status": "confirmed", "booking_reference": "SAME01",
         "travelers": [{"raw_name": PASSENGER}],
         "lodging": {"property_name": "Hotel Example",
                     "place": {"raw": "Hotel Example", "name": "Hotel Example", "city": "Lisbon",
                               "country": "PT", "lat": 38.72, "lon": -9.14},
                     "check_in": _time("2031-03-05", "date"),
                     "check_out": _time("2031-03-08", "date")}}


class Person:
    """One account with a row in every table that holds people's data. Its own
    words all carry `mark`, so finding it in an answer is a leak."""

    def __init__(self, s, name, admin=False):
        self.name, self.mark, self.companion = name, f"{name}mark", f"{name} companion"
        k = self.mark
        t = m.TravelerIdentity(display_name=PASSENGER, kind="guest", notes=f"{k} traveller")
        s.add(t)
        s.flush()
        self.user = u = m.User(username=f"{name}-account", email=f"{name}@example.test",
                               auth_source="local", is_admin=admin, traveler_id=t.id,
                               password_hash=authn.hash_password(f"{k}-pw"))
        s.add(u)
        s.flush()
        t.owner_id = u.id
        guest = m.TravelerIdentity(display_name=self.companion, kind="guest", owner_id=u.id)
        trip = m.Trip(name=f"{k} trip", owner_id=u.id, start_date=SPAN[0], end_date=SPAN[1],
                      notes=f"{k} trip notes", expense_currency="CAD")
        s.add_all([guest, trip])
        s.flush()
        s.add_all([m.TripTraveler(trip_id=trip.id, traveler_id=x) for x in (t.id, guest.id)])
        tid, uid = trip.id, u.id

        def add(cls, **kw):
            row = cls(**kw)
            s.add(row)
            s.flush()
            return row

        # Shared with a second account of their own, so shares have a row too.
        friend = add(m.User, username=f"{name}-friend", auth_source="local")
        add(m.TripMember, trip_id=tid, user_id=friend.id)
        asked = add(m.TripShareRequest, trip_id=tid, requested_by=uid, user_id=friend.id,
                    typed=f"{k}@example.test", expires_at=NOW + timedelta(days=9))

        away = add(m.TripLink, trip_id=tid, role="viewer", name=f"{k} faraway", created_by=uid,
                   traveler_id=guest.id, credential_hash=f"{k}-credential", joined_at=NOW,
                   guest_server=f"{name}-friend.example.test")

        # And a trip on another server that they joined (SPEC-14 §6).
        copy = add(m.Trip, name=f"{k} joined trip", owner_id=uid, source="linked",
                   start_date="2031-05-01", end_date="2031-05-05")
        joined = add(m.LinkedTrip, user_id=uid, trip_id=copy.id, state="ok",
                     host_url=f"https://{name}-host.example.test", name=f"{k} joined trip")
        host = add(m.TravelerIdentity, display_name=f"{k} host", kind="guest", generic=True,
                   owner_id=uid, link_id=joined.id)
        add(m.TripTraveler, trip_id=copy.id, traveler_id=host.id)
        joined.costs = {                               # what its host sent of them (D-298)
            "currency": "EUR", "total": "60", "unlisted": 0, "transfers": [],
            "balances": [{"person": host.id, "paid": "60", "share": "60", "net": "0"}],
            "list": [{"ref": "cost", "id": f"{k}-cost", "kind": "expense",
                      "title": f"{k} hosted cost", "date": "2031-05-02", "category": "food",
                      "split": "equal", "amount": "60", "currency": "EUR", "rate": "1",
                      "converted": "60", "paid_by": host.id,
                      "shares": [{"person": host.id, "amount": "60"}]}]}
        theirs = add(m.TripActivity, trip_id=copy.id, type="dining", starts_at="2031-05-02T19:00",
                     values={"name": f"{k} bistro", "when": "2031-05-02T19:00",
                             "address": "1 Example Street", "sourceLink": "see the email",
                             "mapLink": "https://maps.app.goo.gl/example"})
        self.joined = {"trip_id": copy.id, "trip": copy.id, "activity_id": theirs.id,
                       "traveler_id": host.id, "traveler_ids": [host.id],
                       "person_id": host.id, "for": host.id}

        act = add(m.TripActivity, trip_id=tid, type="note", starts_at="2031-03-04T09:00",
                  values={"title": f"{k} walk", "when": "2031-03-04T09:00"},
                  proposed_start="2031-03-04T10:00", proposed_by=uid, proposed_at=NOW)
        add(m.TripActivityTraveler, activity_id=act.id, traveler_id=t.id)
        add(m.TripLinkEdit, link_id=away.id, request_id="r" * 32, body_hash="b" * 64, trip_id=tid,
            activity_id=act.id, traveler_id=guest.id, action="change")
        add(m.RosterWait, owner_id=uid, traveler_id=guest.id)          # SPEC-16 §6
        budget = add(m.TripBudgetItem, trip_id=tid, owner_id=uid, title=f"{k} planned",
                     amount="120.00", currency="CAD", notes=f"{k} budget notes")
        add(m.TripBudgetTraveler, budget_item_id=budget.id, traveler_id=t.id)
        spent = add(m.TripExpense, trip_id=tid, owner_id=uid, title=f"{k} dinner", amount="60.00",
                    currency="CAD", payer_id=t.id, spent_on="2031-03-04", notes=f"{k} cost notes")
        add(m.TripExpenseShare, expense_id=spent.id, traveler_id=t.id, amount="60.00")
        comment = add(m.TripExpenseComment, expense_id=spent.id, trip_id=tid, author_id=uid,
                      body=f"{k} comment")
        add(m.TripRate, trip_id=tid, currency="EUR", quote="CAD", rate_date="2031-03-04",
            rate="1.5", source="frankfurter", fetched_by=uid)

        run = add(m.DiscoveryRun, trip_id=tid, user_id=uid, status="done", phase=f"{k} phase",
                  finished_at=NOW)
        finding = add(m.DiscoveryFinding, run_id=run.id, trip_id=tid, user_id=uid, topic="food",
                      scope="city", place_key=PLACE, status="draft", body_md=f"{k} research")
        found = add(m.DiscoveryItem, finding_id=finding.id, trip_id=tid, user_id=uid, topic="food",
                    place_key=PLACE, kind="restaurant", name=f"{k} cafe")
        add(m.DiscoveryExclusion, trip_id=tid, user_id=uid, place_key=f"PT:{k}")
        plan = add(m.PackingPlan, trip_id=tid, user_id=uid, status="done")
        packed = add(m.PackingItem, plan_id=plan.id, trip_id=tid, user_id=uid, category="clothing",
                     item_key="clothing:socks", label=f"{k} socks", status="draft")

        entry = add(m.JournalEntry, owner_id=uid, trip_id=tid, entry_date="2031-03-04",
                    body=f"{k} diary", source="web")
        # The same place on both maps, so a lookup by its key would cross.
        place = add(m.SavedPlace, owner_id=uid, place_key="osm:same", name=f"{k} viewpoint",
                    name_key=f"{k} viewpoint", lat=38.71, lon=-9.13, notes=f"{k} place notes",
                    status="saved", search_text=f"{k} viewpoint", country_code="PT",
                    locality="Lisbon")
        add(m.SavedPlaceFiling, owner_id=uid, place_id=place.id, trip_id=tid, activity_id=act.id)
        lst = add(m.PlaceList, owner_id=uid, name=f"{k} list")
        add(m.PlaceListMember, owner_id=uid, list_id=lst.id, place_id=place.id)
        thing = add(m.InventoryItem, user_id=uid, label=f"{k} jacket", category="clothing")
        tpl = add(m.PackingTemplate, user_id=uid, type_key="base", name=f"{k} template")
        add(m.PackingTemplateItem, template_id=tpl.id, inventory_item_id=thing.id)
        bag = add(m.Bag, user_id=uid, label=f"{k} bag", kind="carry_on")
        home = add(m.HomeProfile, traveler_id=t.id, kind="residence", label=f"{k} home",
                   lat=43.6, lon=-79.6, radius_km=50.0, country="CA")
        add(m.PackingProfile, traveler_id=t.id, values={"notes": f"{k} packing"})
        add(m.DiscoveryProfile, traveler_id=t.id, values={"notes": f"{k} tastes"})
        doc = add(m.Document, owner_id=uid, sha256="ab" * 32, content_type="application/pdf",
                  size_bytes=9, filename=f"{k}.pdf", trip_id=tid)

        key = add(m.ApiKey, client_name=f"{k} key", key_hash=f"{k}-key", user_id=uid)
        batch = add(m.IngestBatch, api_key_id=key.id, user_id=uid, status="received",
                    payload={"subject": f"{k} email"})
        add(m.InboxMessage, message_key=f"{k}-msg", user_id=uid, outcome="captured",
            detail=f"{k} detail", batch_id=batch.id)
        add(m.InboxAddress, user_id=uid, token=f"{k}token")
        link = add(m.UserIntegration, user_id=uid, kind="airtrail", enabled=False,
                   base_url=f"https://{name}-flights.example.test")
        token = add(m.PersonalApiToken, user_id=uid, name=f"{k} token", token_hash=f"{k}-pat")
        add(m.UserMfa, user_id=uid)
        add(m.MfaRecoveryCode, user_id=uid, code_hash=f"{k}-recovery")
        client = add(m.OAuthClient, id=f"{k}-client", name=f"{k} app", redirect_uris=[],
                     created_by=uid)
        grant = add(m.OAuthGrant, client_id=client.id, user_id=uid,
                    expires_at=NOW + timedelta(days=9))
        add(m.AccountEvent, user_id=uid, actor_id=uid, action="login", detail=f"{k} event")
        export = add(m.ArchiveExport, user_id=uid, status="ready", finished_at=NOW,
                     expires_at=NOW + timedelta(days=5))
        # The same original imported by each of them (D-284): one row per person.
        add(m.Origin, user_id=uid, via="import", server_id="other-server", kind="trip",
            origin_id="same-original", local_id=tid)
        # Their household, with the friend in it and someone asked (SPEC-16).
        family = add(m.Household, name=f"{k} family")
        for who, role in ((u, "manager"), (friend, "member")):
            add(m.HouseholdMember, user_id=who.id, household_id=family.id, role=role)
        # An account the household looks after (SPEC-16 §4.1).
        kid = add(m.User, username=f"{name}-kid", auth_source="local")
        add(m.HouseholdMember, user_id=kid.id, household_id=family.id, role="member",
            managed=True)
        add(m.AccountMark, user_id=kid.id, made_by=uid, made_at=NOW)
        invited = add(m.HouseholdInvite, household_id=family.id, created_by=uid,
                      typed=f"{k}-cousin", expires_at=NOW + timedelta(days=5))
        # Someone without a login whom they look after there.
        child = add(m.TravelerIdentity, display_name=f"{k} child", kind="guest", owner_id=u.id,
                    household_id=family.id)
        s.commit()
        self.trip_id = tid
        items = self._pipeline(s, batch.id)
        add(m.CommitAttempt, item_id=items[0], target="yonder", response_body=f"{k} answer")
        s.commit()

        self.travellers = {t.id, guest.id, host.id, child.id}

        # What each id in a route or a tool stands for. `item_id` means a
        # different table per route, see `_id_for`.
        self.ids = {
            "trip_id": tid, "trip": tid, "activity_id": act.id, "expense_id": spent.id,
            "comment_id": comment.id, "budget_item_id": budget.id, "fid": finding.id,
            "finding_id": finding.id, "discovery_item_id": found.id, "packing_item_id": packed.id,
            "entry_id": entry.id, "place_id": place.id, "list_id": lst.id, "list_ids": [lst.id],
            "lists": [lst.id], "place_ids": [place.id], "inventory_item_id": thing.id,
            "template_id": tpl.id, "template_ids": [tpl.id], "bag_id": bag.id, "bag_ids": [bag.id],
            "profile_id": home.id, "doc_id": doc.id, "batch_id": batch.id, "review_id": items[0],
            "item_ids": items, "traveler_id": guest.id, "traveler_ids": [guest.id],
            "payer_id": guest.id, "from_traveler_id": guest.id, "to_traveler_id": t.id,
            "user_id": uid, "grant_id": grant.id, "token_id": token.id, "export_id": export.id,
            "job_id": run.id, "integration_id": link.id, "request_id": asked.id,
            "link_id": away.id, "member_id": friend.id,
            "account_id": kid.id, "invite_id": invited.id,
            "person_id": child.id, "for": child.id}

    def _pipeline(self, s, batch_id):
        """Their bookings, through every stage as their own buttons run it."""
        rows = [m.TravelItem(item_type=p["item_type"], schema_version="1.4.0",
                             owner_id=self.user.id, batch_id=batch_id,
                             source={"type": "gmail", "ref": f"{self.mark} source",
                                     "received_at": NOW.isoformat(), "capture_context": {}},
                             extraction={"extractor": "llm", "model": "test", "confidence": 0.9,
                                         "ran_at": NOW.isoformat(), "payload": p},
                             status={"extract": "ok", "resolve": "pending"})
                for p in (FLIGHT, HOTEL)]
        s.add_all(rows)
        s.commit()
        mine, clients = scope.capture_edit_filter(self.user), integrations.ClientCache(s)
        resolve_pending(s, item_filter=mine, clients_for=clients)
        for i in rows:
            assert i.revision["action"] == "create", (self.name, i.revision)
            i.review = {**(i.review or {}), "required": False, "action_taken": "approved"}
        s.commit()
        out = commit_pending(s, dry_run=False, item_filter=mine, clients_for=clients)
        assert out["writes_failed"] == 0, out
        assert {i.trip_id for i in rows} == {self.trip_id}, self.name
        return [i.id for i in rows]


# ------------------------------------------------------------------ the server
@pytest.fixture(scope="module")
def world(tmp_path_factory):
    """A database of its own, so "nothing of Ana's changed" can compare all of it."""
    before = db.SessionLocal.kw["bind"]
    url = settings.database_url
    if url.startswith("sqlite"):
        engine = sqlalchemy.create_engine(
            f"sqlite:///{tmp_path_factory.mktemp('two')}/two.sqlite3")
    else:
        with before.begin() as c:
            c.execute(sqlalchemy.text("DROP SCHEMA IF EXISTS two_accounts CASCADE"))
            c.execute(sqlalchemy.text("CREATE SCHEMA two_accounts"))
        engine = sqlalchemy.create_engine(
            url, connect_args={"options": "-csearch_path=two_accounts"})
    mp = pytest.MonkeyPatch()
    for k, v in (("auth_required", True), ("auth_cookie_secure", False),
                 ("auth_proxy_header_trust", False), ("airtrail_token", ""),
                 ("adventurelog_api_key", ""), ("documents_dir", str(tmp_path_factory.mktemp("docs"))),
                 ("export_dir", str(tmp_path_factory.mktemp("exports")))):
        mp.setattr(settings, k, v)
    m.Base.metadata.create_all(engine)
    db.SessionLocal.configure(bind=engine)
    try:
        with db.SessionLocal() as s:
            people = {n: Person(s, n, admin=n == "root") for n in ("ana", "ben", "root")}
        with TestClient(app, follow_redirects=False, raise_server_exceptions=False) as c:
            yield people, c, engine
    finally:
        db.SessionLocal.configure(bind=before)
        engine.dispose()
        mp.undo()


def _rows(engine):
    """Every row of every table, by table and primary key."""
    out = {}
    with engine.connect() as c:
        for t in m.Base.metadata.sorted_tables:
            for r in c.execute(t.select()).mappings():
                out[(t.name, *(r[k.name] for k in t.primary_key))] = dict(r)
    return out


def _belongs_to(rows, person):
    """The rows that are this person's or point at them: their words, an id of
    theirs, or (small numbers, so by column) one of their travellers."""
    ids = _secrets(person)
    out = {}
    for key, row in rows.items():
        text = json.dumps(row, default=str, sort_keys=True)
        cols = [x.column for x in ownership.REGISTRY[key[0]].links
                if x.holds == ownership.TRAVELLER] + ["payer_id"]
        if any(x in text for x in ids) or any(row.get(c) in person.travellers for c in cols):
            out[key] = text
    return out


def _secrets(person):
    """What must never reach anyone else: their words, names and row ids."""
    ids = [v for v in person.ids.values() if isinstance(v, str)]
    lists = [x for v in person.ids.values() if isinstance(v, list) for x in v]
    return {person.mark, person.companion, person.user.username, person.user.email,
            *(str(x) for x in ids + lists if len(str(x)) > 20)}


# ------------------------------------------------------------------ asking
def _web_or_api(who, path):
    """The headers and cookies each kind of route takes."""
    if path.startswith("/api/"):
        return {"headers": {"Authorization": f"Bearer {authn.issue_access_token(who.user)}"}}
    return {"headers": {"Cookie": f"{settings.auth_cookie_name}="
                                  f"{authn.issue_web_token(who.user)}"}}


def _operations():
    for path, ops in sorted(app.openapi()["paths"].items()):
        for method, op in ops.items():
            yield method, path, op


def _schema(node, defs=None):
    while "$ref" in node:
        defs = defs or app.openapi()["components"]["schemas"]
        node = defs[node["$ref"].rsplit("/", 1)[1]]
    return node


# `item_id` is a different table in each part of the app.
_ITEM = (("/review/", "review_id"), ("pack-item", "packing_item_id"),
         ("packing-item", "packing_item_id"), ("discovery-item", "discovery_item_id"),
         ("/budget/", "budget_item_id"), ("/costs/plan/", "budget_item_id"),
         ("inventory", "inventory_item_id"))
_TOOL_ITEM = {"get_review_item": "review_id", "assign_review_item_to_trip": "review_id",
              "set_packing_status": "packing_item_id", "update_packing_item": "packing_item_id",
              "add_item_to_timeline": "discovery_item_id",
              "update_budget_item": "budget_item_id", "delete_budget_item": "budget_item_id"}
_PLAIN = {"day": "2031-03-04", "code": "EUR", "place_key": PLACE, "kind": "airtrail",
          "action": "approve"}


def _id_for(person, name, where):
    if name == "item_id":
        kind = _TOOL_ITEM.get(where) or next((k for part, k in _ITEM if part in where), None)
        assert kind, f"which table is item_id on {where}? Teach _ITEM or _TOOL_ITEM"
        return person.ids[kind]
    return person.ids.get(name)


def _example(node, name, person, where, defs=None):
    """A valid value for one field, using the person's ids where it takes one."""
    known = _id_for(person, name, where) if name != "item_id" or where in _TOOL_ITEM else None
    if known is not None:
        return known
    node = _schema(node, defs)
    for key in ("anyOf", "oneOf", "allOf"):
        if key in node:
            return _example(next((x for x in node[key] if x.get("type") != "null")), name,
                            person, where, defs)
    if "default" in node and node["default"] is not None:
        return node["default"]
    if "const" in node:
        return node["const"]
    if node.get("enum"):
        return node["enum"][0]
    kind = node.get("type")
    if kind == "object" or "properties" in node:
        return _body(node, person, where, defs)
    if kind == "array":
        return [_example(node["items"], name, person, where, defs)]
    if kind in ("integer", "number"):
        return max(1, node.get("minimum", 1))
    if kind == "boolean":
        return True
    if "date" in name or name.endswith("_on") or name in ("start", "end"):
        return "2031-03-05"
    if "currency" in name:
        return "CAD"
    if "amount" in name:
        return "10.00"
    if name in ("type", "activity_type"):
        return "note"
    return "x" * max(1, node.get("minLength", 1))


def _body(node, person, where, defs=None):
    """The required fields, and every field that takes an id."""
    node = _schema(node, defs)
    need = node.get("required", [])
    return {k: _example(v, k, person, where, defs) for k, v in node.get("properties", {}).items()
            if k in need or k in person.ids}


def _ask(client, who, method, path, op, person, ids):
    """The route at `path` as `who`, with `ids` in the address and `person`'s ids
    in the query and the body."""
    def fill(match):
        name = match[1]
        value = ids.get(name) if name != "item_id" else _id_for(person, name, path)
        value = _PLAIN.get(name) if value is None else value
        assert value is not None, f"{path} takes {name}: add it to Person.ids or _PLAIN"
        return str(value)

    kw = _web_or_api(who, path)
    kw["params"] = {q["name"]: person.ids[q["name"]] for q in op.get("parameters", [])
                    if q["in"] == "query" and q["name"] in person.ids}
    if method != "get":
        content = op.get("requestBody", {}).get("content", {})
        if "application/json" in content:
            kw["json"] = _body(content["application/json"]["schema"], person, path)
        elif not path.startswith("/api/"):
            # Many pages read their form by hand, so it isn't in the schema.
            form = next((_body(c["schema"], person, path) for c in content.values()), {})
            kw["data"] = {k: v for k, v in {**person.ids, **form}.items()
                          if not isinstance(v, dict)}
    return client.request(method, re.sub(r"{(\w+)}", fill, path), **kw)


def _leaks(r, person, allowed=()):
    """What of theirs is in the answer. An id that was in the question isn't news."""
    asked = r.request.url.path.split("/") + list(r.request.url.params.values())
    text = r.text + r.headers.get("location", "")
    return sorted(x for x in _secrets(person) - set(allowed) if x in text and x not in asked)


# ------------------------------------------------------------------ the rules
# Pages an admin runs the accounts from: they name the accounts, and the travellers
# an account can be linked to (D-124), nothing more.
ADMIN_PAGES = {"/users", "/settings/integrations"}

# Answered from no one's data (a blank form, an "off" notice, a finished job), so
# the answer is the same whoever's id is in the address.
NOT_PERSONAL = {"/trips/{trip_id}/activity/fields", "/trips/{trip_id}/adventurelog",
                "/review/jobs/{job_id}", "/review/jobs/{job_id}/dismiss"}
# Ana herself gets no page from these here: a fresh confirmation, a job that is
# really running, a capture that needs filling in.
NOTHING_THERE = {"/account/export/{export_id}/download", "/api/v1/jobs/{job_id}",
                 "/review/item/{item_id}/manual"}
# Doing these to one's own trip is meant to reach another account, or ends the
# trip the other requests need. Their rules have tests of their own.
OWN_TRIP_ONLY = {"/trips/{trip_id}/delete", "/trips/{trip_id}/cancel", "/trips/{trip_id}/owner",
                 "/api/v1/trips/{trip_id}/owner"}


def _takes_an_id(path, person):
    """Not /users/…: there an admin manages the account itself."""
    return not path.startswith("/users") and any(
        n in person.ids or n == "item_id" for n in re.findall(r"{(\w+)}", path))


def _changed(engine, ana, before):
    now = _belongs_to(_rows(engine), ana)
    return now, sorted({k[0] for k in before.keys() | now.keys()
                        if before.get(k) != now.get(k)})


def _sweep(world, who, person_ids, wanted):
    """Every operation `wanted` picks, as `who`: what went wrong, one line each."""
    people, client, engine = world
    ana, bad, asked = people["ana"], [], 0
    before = _belongs_to(_rows(engine), ana)
    for method, path, op in _operations():
        if not wanted(method, path):
            continue
        asked += 1
        r = _ask(client, people[who], method, path, op, ana, person_ids(people[who], ana))
        before, changed = _changed(engine, ana, before)
        if changed:
            bad.append(f"{method} {path} ({r.status_code}) changed Ana's {changed}")
        if leaks := _leaks(r, ana):
            bad.append(f"{method} {path} ({r.status_code}) shows {leaks}")
        if r.status_code == 422 or r.status_code >= 500:
            bad.append(f"{method} {path} never got as far as whose it is: {r.status_code} "
                       f"{r.text[:200]}")
        if method == "get" and r.status_code not in (403, 404) and path not in NOT_PERSONAL:
            bad.append(f"get {path} answered {r.status_code} for Ana's id")
    assert asked > 20
    return bad


def test_every_table_with_peoples_data_has_a_row_of_each(world):
    """So a new table joins these tests: give `Person` a row in it."""
    people, _, engine = world
    # Sign-in secrets with a life of minutes, and rows no page lists by person.
    skip = {"refresh_tokens", "password_reset_tokens", "oauth_codes", "ai_calls",
            "account_deletions", "artifacts"}
    tables = {t for t, e in ownership.REGISTRY.items() if e.group != ownership.SERVER} - skip
    filled = {k[0] for k in _rows(engine)}
    assert not tables - filled


def test_ana_can_open_her_own(world):
    """The addresses below are real ones: Ana gets an answer from each."""
    people, client, _ = world
    ana, bad = people["ana"], []
    for method, path, op in _operations():
        if method == "get" and _takes_an_id(path, ana) and path not in NOTHING_THERE:
            r = _ask(client, ana, method, path, op, ana, ana.ids)
            if r.status_code not in (200, 409, 410):    # 409/410: found, but not possible now
                bad.append(f"{path}: {r.status_code} {r.text[:100]}")
    assert not bad, "\n".join(bad)


@pytest.mark.parametrize("who", ["ben", "root"])
def test_nobody_else_can_reach_anas_rows(world, who):
    bad = _sweep(world, who, lambda me, ana: ana.ids,
                 lambda method, path: _takes_an_id(path, world[0]["ana"]))
    assert not bad, "\n".join(bad)


@pytest.mark.parametrize("who", ["ben", "root"])
def test_nor_through_a_trip_of_their_own(world, who):
    """Their trip in the address, Ana's activity, expense, traveller… after it or
    in the body."""
    people, client, engine = world
    ana, me, bad = people["ana"], people[who], []
    before = _belongs_to(_rows(engine), ana)
    for method, path, op in _operations():
        if "{trip_id}" not in path or path in OWN_TRIP_ONLY:
            continue
        inside = [n for n in re.findall(r"{(\w+)}", path) if n != "trip_id"
                  and (n in ana.ids or n == "item_id")]
        if method == "get" and not inside:
            continue
        r = _ask(client, me, method, path, op, ana, {**ana.ids, "trip_id": me.trip_id})
        before, changed = _changed(engine, ana, before)
        if changed:
            bad.append(f"{method} {path} ({r.status_code}) changed Ana's {changed}")
        if leaks := _leaks(r, ana):
            bad.append(f"{method} {path} ({r.status_code}) shows {leaks}")
        if inside and method == "get" and r.status_code not in (403, 404):
            bad.append(f"get {path} answered {r.status_code}")
    assert not bad, "\n".join(bad)


@pytest.mark.parametrize("who", ["ben", "root"])
def test_their_own_pages_and_lists_hold_nothing_of_anas(world, who):
    """Ids in the query or the body are Ana's; everything else is their own."""
    people, client, engine = world
    ana, me, bad = people["ana"], people[who], []
    before = _belongs_to(_rows(engine), ana)
    for method, path, op in _operations():
        mine = _takes_an_id(path, me)
        if re.search(r"{\w+}", path) and not (mine and method == "get"):
            continue
        if method != "get" and path.startswith(("/account", "/logout", "/api/v1/auth/", "/login",
                                                "/oauth", "/setup", "/register", "/users")):
            continue                                    # their own sign-in, or an admin's work
        r = _ask(client, me, method, path, op, me if mine else ana, me.ids)
        before, changed = _changed(engine, ana, before)
        if changed:
            bad.append(f"{method} {path} ({r.status_code}) changed Ana's {changed}")
        if r.status_code >= 500:
            bad.append(f"{method} {path}: {r.status_code}")
        allowed = set()
        if who == "root" and path in ADMIN_PAGES:
            allowed = {ana.user.username, ana.user.id, ana.user.email, ana.companion,
                       # her friend and her child are accounts too
                       ana.ids["member_id"], ana.ids["account_id"]}
        if leaks := _leaks(r, ana, allowed):
            bad.append(f"{method} {path} ({r.status_code}) shows {leaks}")
    assert not bad, "\n".join(bad)


@pytest.mark.parametrize("who", ["ben", "root"])
def test_no_agent_tool_reaches_them_either(world, who):
    people, client, engine = world
    ana, me, bad, refused = people["ana"], people[who], [], 0
    with db.SessionLocal() as s:
        token = oauth.create_pat(s, s.get(m.User, me.user.id), "two accounts")[1]

    def rpc(method, params):
        r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method,
                                      "params": params},
                        headers={"accept": "application/json, text/event-stream",
                                 "mcp-protocol-version": "2025-06-18",
                                 "authorization": f"Bearer {token}"})
        return r.json()["result"]

    before = _belongs_to(_rows(engine), ana)
    for tool in rpc("tools/list", {})["tools"]:
        name, takes = tool["name"], tool["inputSchema"]
        args = _body(takes, ana, name, takes.get("$defs"))
        for trip in {args.get("trip_id"), me.trip_id if "trip_id" in args else None}:
            out = rpc("tools/call", {"name": name, "arguments": {
                **args, **({"trip_id": trip} if trip else {})}})
            text = json.dumps(out)
            refused += "not found" in text
            before, changed = _changed(engine, ana, before)
            if changed:
                bad.append(f"{name} changed Ana's {changed}")
            sent = json.dumps(args)
            if leaks := [x for x in _secrets(ana) if x in text and x not in sent]:
                bad.append(f"{name} shows {leaks}")
            if "validation error" in text:
                bad.append(f"{name} never got as far as whose it is: {text[:300]}")
    assert refused > 20
    assert not bad, "\n".join(bad)
