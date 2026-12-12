"""YONDER-108 — the remote MCP server at /mcp (Streamable HTTP, stateless JSON).

Auth (401 + resource-metadata pointer; bearer only), the tool list, a happy
path per tool, per-user scoping and admin sharing through every tool family,
the research-finding tool landing on the caller's Discover only, and the
assign-trip filing rule (API + tool). SQLite via conftest.
"""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    from fastapi.testclient import TestClient
    DEPS = True
except ImportError:
    DEPS = False

if DEPS:
    from app import authn, oauth
    from app.config import settings
    from app.db import SessionLocal, engine
    from app.main import app
    from app.models import (AccountEvent, Base, DiscoveryFinding, DiscoveryItem, IngestBatch,
                            JournalEntry, OAuthGrant, PackingItem, PackingPlan,
                            PersonalApiToken, SavedPlace, TravelerIdentity, TravelItem, Trip,
                            TripActivity, TripTraveler, User)

    Base.metadata.create_all(engine)
    settings.auth_cookie_secure = False

    ALL_TOOLS = {"list_trips", "get_trip", "update_trip", "dashboard",
                 "create_trip", "list_trip_travelers", "add_trip_traveler",   # YONDER-404
                 "remove_trip_traveler",
                 "list_discovery_places", "set_discovery_place",   # YONDER-264
                 "list_activity_types", "add_activity", "update_activity",
                 "delete_activity", "generate_packing", "set_packing_status",
                 "add_packing_item", "create_journal_entry", "list_journal_entries",
                 "get_journal_entry", "update_journal_entry", "attach_journal_entry",
                 "capture_url", "list_review", "get_review_item",
                 "assign_review_item_to_trip", "save_research", "save_city_guide",
                 "save_phrases", "add_item_to_timeline", "get_discovery_profile",
                 "save_safety", "list_saved_places", "save_places", "update_saved_place",
                 "file_saved_place", "remove_saved_place", "import_places_csv",   # D-243
                 "list_place_lists", "create_place_list", "update_place_list",   # D-236
                 "delete_place_list", "set_saved_place_lists",
                 "list_expenses", "add_expense",
                 "record_settlement", "delete_expense", "save_budget", "delete_budget_item",
                 "comment_on_expense",
                 "update_expense", "set_trip_currency", "refresh_rate",      # YONDER-410
                 "update_budget_item", "delete_expense_comment", "update_packing_item",
                 "delete_journal_entry", "duplicate_journal_entry", "list_documents",
                 "delete_document"}

    @pytest.fixture(scope="module")
    def client():
        with TestClient(app) as c:          # runs the lifespan (MCP session manager)
            yield c

    def _teardown(s):
        tids = [t.id for t in s.query(Trip).filter(Trip.name.like("MX %")).all()]
        from app import expenses as expenses_svc
        for tid in tids:
            expenses_svc.purge_trip(s, tid)
        for model in (TripTraveler, TripActivity, DiscoveryItem, DiscoveryFinding,
                      PackingItem, PackingPlan):
            s.query(model).filter(model.trip_id.in_(tids)).delete(synchronize_session=False)
        s.query(Trip).filter(Trip.id.in_(tids)).delete(synchronize_session=False)
        uids = [u.id for u in s.query(User).filter(User.username.like("mx-%")).all()]
        s.query(TravelItem).filter(TravelItem.owner_id.in_(uids)).delete(synchronize_session=False)
        s.query(IngestBatch).filter(IngestBatch.user_id.in_(uids)).delete(synchronize_session=False)
        s.query(JournalEntry).filter(JournalEntry.owner_id.in_(uids)).delete(synchronize_session=False)
        s.query(SavedPlace).filter(SavedPlace.owner_id.in_(uids)).delete(synchronize_session=False)
        s.query(PersonalApiToken).filter(PersonalApiToken.user_id.in_(uids)).delete(
            synchronize_session=False)
        s.query(OAuthGrant).filter(OAuthGrant.user_id.in_(uids)).delete(synchronize_session=False)
        s.query(AccountEvent).filter(AccountEvent.user_id.in_(uids)).delete(synchronize_session=False)
        from app.models import Bag, InventoryItem, PackingProfile
        for model in (InventoryItem, Bag):
            s.query(model).filter(model.user_id.in_(uids)).delete(synchronize_session=False)
        s.query(User).filter(User.id.in_(uids)).delete(synchronize_session=False)
        mx = [t.id for t in s.query(TravelerIdentity).filter(
            TravelerIdentity.display_name.like("MX %"))]
        s.query(PackingProfile).filter(PackingProfile.traveler_id.in_(mx)).delete(
            synchronize_session=False)
        s.query(TravelerIdentity).filter(TravelerIdentity.id.in_(mx)).delete(
            synchronize_session=False)
        s.commit()

    @pytest.fixture()
    def w(monkeypatch):
        """alice + bob travel together on "MX Shared"; bob also has a private
        trip and has opted out of sharing; carol shares; the admin is nobody's
        traveller."""
        monkeypatch.setattr(settings, "auth_proxy_header_trust", False)
        with SessionLocal() as s:
            _teardown(s)
            ta, tb = TravelerIdentity(display_name="MX Alice", kind="guest"), \
                TravelerIdentity(display_name="MX Bob", kind="guest")
            s.add_all([ta, tb]); s.flush()
            alice = User(username="mx-alice", auth_source="local", traveler_id=ta.id,
                         password_hash=authn.hash_password("pw"))
            bob = User(username="mx-bob", auth_source="local", traveler_id=tb.id,
                       share_with_admins=False, password_hash=authn.hash_password("pw"))
            carol = User(username="mx-carol", auth_source="local", share_with_admins=True)
            admin = User(username="mx-admin", auth_source="local", is_admin=True)
            s.add_all([alice, bob, carol, admin]); s.flush()
            shared = Trip(name="MX Shared", source="manual", owner_id=alice.id,
                          start_date="2027-06-01", end_date="2027-06-08")
            private = Trip(name="MX Bob Private", source="manual", owner_id=bob.id)
            carols = Trip(name="MX Carol", source="manual", owner_id=carol.id)
            s.add_all([shared, private, carols]); s.flush()
            s.add_all([TripTraveler(trip_id=shared.id, traveler_id=ta.id, role="owner"),
                       TripTraveler(trip_id=shared.id, traveler_id=tb.id, role="companion")])
            act = TripActivity(trip_id=shared.id, type="note", starts_at="2027-06-02T09:00",
                               values={"title": "Pack snacks", "when": "2027-06-02T09:00"})
            bob_note = JournalEntry(owner_id=bob.id, entry_date="2027-06-01", body="mx bob diary",
                                    source="web")
            admin_cap = TravelItem(owner_id=admin.id, canonical_key="mx:admincap", source={},
                                   status={})
            alice_cap = TravelItem(owner_id=alice.id, canonical_key="mx:alicecap", source={},
                                   status={})
            s.add_all([act, bob_note, admin_cap, alice_cap]); s.commit()
            ids = {"alice": alice.id, "bob": bob.id, "carol": carol.id, "admin": admin.id,
                   "ta": ta.id, "tb": tb.id, "shared": shared.id, "private": private.id,
                   "carols": carols.id, "act": act.id, "bob_note": bob_note.id,
                   "admin_cap": admin_cap.id, "alice_cap": alice_cap.id}
        yield ids
        with SessionLocal() as s:
            _teardown(s)

    def _tok(uid):
        with SessionLocal() as s:
            return oauth.create_pat(s, s.get(User, uid), "mcp test")[1]

    _H = {"accept": "application/json, text/event-stream",
          "mcp-protocol-version": "2025-06-18"}

    def _rpc(client, tok, method, params=None, headers=None):
        h = {**_H, **({"authorization": f"Bearer {tok}"} if tok else {}), **(headers or {})}
        return client.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 1,
                                                    "method": method, "params": params or {}})

    def call(client, tok, tool, /, **args):
        """→ (ok, payload). payload = the tool's JSON result, or its error text."""
        r = _rpc(client, tok, "tools/call", {"name": tool, "arguments": args})
        assert r.status_code == 200, r.text
        res = r.json()["result"]
        if res.get("isError"):
            return False, res["content"][0]["text"]
        if "structuredContent" in res:
            return True, res["structuredContent"]
        return True, json.loads(res["content"][0]["text"])

    def ok(client, tok, tool, /, **args):
        good, out = call(client, tok, tool, **args)
        assert good, f"{tool} failed: {out}"
        return out

    # ------------------------------------------------------------------ auth
    def test_401_without_token_points_at_metadata(client):
        r = client.post("/mcp", headers=_H, json={"jsonrpc": "2.0", "id": 1,
                                                  "method": "tools/list"})
        assert r.status_code == 401
        www = r.headers["www-authenticate"]
        assert www.startswith("Bearer ")
        assert 'resource_metadata="http://testserver/.well-known/oauth-protected-resource"' in www
        assert "invalid_token" not in www
        meta = client.get("/.well-known/oauth-protected-resource").json()
        assert meta["resource"] == "http://testserver/mcp"

    def test_401_with_bad_token(client):
        r = _rpc(client, "ypat_nope", "tools/list")
        assert r.status_code == 401 and 'error="invalid_token"' in r.headers["www-authenticate"]
        r = _rpc(client, "not.a.jwt", "tools/list")
        assert r.status_code == 401

    def test_401_even_with_auth_gate_on(client, monkeypatch):
        monkeypatch.setattr(settings, "auth_required", True)
        r = client.post("/mcp", headers=_H, json={}, follow_redirects=False)
        assert r.status_code == 401 and "resource_metadata" in r.headers["www-authenticate"]

    def test_cookie_and_proxy_header_not_accepted(client, w, monkeypatch):
        with SessionLocal() as s:
            web = authn.issue_web_token(s.get(User, w["alice"]))
        r = client.post("/mcp", headers=_H, cookies={settings.auth_cookie_name: web},
                        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert r.status_code == 401
        monkeypatch.setattr(settings, "auth_proxy_header_trust", True)
        r = client.post("/mcp", headers={**_H, "x-authentik-username": "mx-alice"},
                        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert r.status_code == 401

    def test_revoked_token_loses_access(client, w):
        tok = _tok(w["alice"])
        assert _rpc(client, tok, "tools/list").status_code == 200
        with SessionLocal() as s:
            row = s.query(PersonalApiToken).filter_by(user_id=w["alice"]).one()
            oauth.revoke_pat(s, s.get(User, w["alice"]), row.id)
        assert _rpc(client, tok, "tools/list").status_code == 401

    def test_oauth_access_token_works(client, w):
        """The token a claude.ai connector gets (YONDER-107) works on /mcp."""
        with SessionLocal() as s:
            cl, _ = oauth.register_client(s, name="Claude", redirect_uris=[
                "https://claude.ai/api/mcp/auth_callback"])
            u = s.get(User, w["alice"])
            g = OAuthGrant(client_id=cl.id, user_id=u.id, token_version=u.token_version,
                           expires_at=oauth._now() + oauth.timedelta(days=1))
            s.add(g); s.commit()
            at = oauth.issue_access(u, g, "http://testserver/mcp")
        assert {t["name"] for t in ok(client, at, "list_trips")["trips"]} >= {"MX Shared"}
        f = ok(client, at, "save_research", trip_id=w["shared"], title="t", body_md="b")
        assert f["external"] and f["agent"] == "Claude"          # the OAuth app's name
        with SessionLocal() as s:
            cl2, _ = oauth.register_client(s, name="Perplexica", redirect_uris=[
                "https://perplexica.example.com/cb"])
            g2 = OAuthGrant(client_id=cl2.id, user_id=u.id, token_version=u.token_version,
                            expires_at=oauth._now() + oauth.timedelta(days=1))
            s.add(g2); s.commit()
            at2 = oauth.issue_access(s.get(User, w["alice"]), g2, "http://testserver/mcp")
        f2 = ok(client, at2, "save_research", trip_id=w["shared"], title="t2", body_md="b2")
        assert f2["agent"] == "Perplexica" and f2["data"]["history"][0]["agent"] == "Claude"
        with SessionLocal() as s:
            oauth.revoke_grant(s, s.get(OAuthGrant, g.id))
        assert _rpc(client, at, "tools/list").status_code == 401

    # ------------------------------------------------------------------ protocol
    def test_initialize_and_tool_list(client, w):
        tok = _tok(w["alice"])
        r = _rpc(client, tok, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                             "clientInfo": {"name": "test", "version": "1"}})
        assert r.status_code == 200
        info = r.json()["result"]
        assert info["serverInfo"]["name"] == "Run·dere" and "save_research" in info["instructions"]
        tools = _rpc(client, tok, "tools/list").json()["result"]["tools"]
        assert {t["name"] for t in tools} == ALL_TOOLS
        for t in tools:
            assert t["description"], t["name"]
        add = next(t for t in tools if t["name"] == "add_activity")
        assert "traveler_ids" in add["inputSchema"]["properties"]
        assert "description" in add["inputSchema"]["properties"]["traveler_ids"]

    # ------------------------------------------------------------------ tools: happy paths
    def test_trip_tools(client, w):
        tok = _tok(w["alice"])
        trips = {t["name"]: t for t in ok(client, tok, "list_trips")["trips"]}
        assert "MX Shared" in trips and "MX Bob Private" not in trips
        snap = ok(client, tok, "get_trip", trip_id=w["shared"])
        assert snap["trip"]["name"] == "MX Shared"
        assert {t["id"] for t in snap["travelers"]} == {w["ta"], w["tb"]}
        assert snap["activities"][0]["traveler_ids"] == []
        out = ok(client, tok, "update_trip", trip_id=w["shared"], name="MX Shared (renamed)",
                 notes="bring boots")
        assert out["name"] == "MX Shared (renamed)"
        with SessionLocal() as s:
            t = s.get(Trip, w["shared"])
            assert t.notes == "bring boots" and t.start_date == "2027-06-01"
        d = ok(client, tok, "dashboard")
        assert "counts" in d and "trip_count" in d

    def test_create_trip_and_roster_tools(client, w):
        """YONDER-404: an agent can create a trip (the user's own, with them on
        it) and manage who's on it, through the same rules as /api/v1."""
        tok = _tok(w["alice"])
        trip = ok(client, tok, "create_trip", name="MX Agent Trip", start_date="2027-09-01",
                  end_date="2027-09-05")
        assert trip["owner_id"] == w["alice"] and trip["can_edit"] is True
        tid = trip["id"]
        roster = ok(client, tok, "list_trip_travelers", trip_id=tid)
        assert [t["id"] for t in roster["travelers"]] == [w["ta"]]
        assert w["tb"] in [a["id"] for a in roster["available"]]
        roster = ok(client, tok, "add_trip_traveler", trip_id=tid, traveler_id=w["tb"])
        assert {t["id"] for t in roster["travelers"]} == {w["ta"], w["tb"]}
        roster = ok(client, tok, "add_trip_traveler", trip_id=tid, name="MX Agent Guest")
        guest = next(t for t in roster["travelers"] if t["display_name"] == "MX Agent Guest")
        assert guest["has_account"] is False
        roster = ok(client, tok, "remove_trip_traveler", trip_id=tid, traveler_id=w["tb"])
        assert w["tb"] not in {t["id"] for t in roster["travelers"]}
        good, err = call(client, tok, "add_trip_traveler", trip_id=tid)
        assert not good and "422" in err
        good, err = call(client, tok, "create_trip", name="  ")
        assert not good and "422" in err
        # bob was taken off, so the trip is alice's alone again
        assert tid not in [t["id"] for t in ok(client, _tok(w["bob"]), "list_trips")["trips"]]

    def test_get_trip_credits_open_meteo_weather(client, w):
        """Open-Meteo's weather is CC BY 4.0: get_trip hands the agent the
        credit to show with it; findings that need none carry null."""
        with SessionLocal() as s:
            s.add_all([
                DiscoveryFinding(trip_id=w["shared"], user_id=w["alice"], topic="weather",
                                 scope="city", place_key="PT:Lisbon", status="draft",
                                 resolver="weather.openmeteo", body_md="mx weather",
                                 data={"high_c": 24, "low_c": 15}),
                DiscoveryFinding(trip_id=w["shared"], user_id=w["alice"], topic="plugs",
                                 scope="country", place_key="PT", status="draft",
                                 resolver="plugs.static", body_md="mx plugs")])
            s.commit()
        snap = ok(client, _tok(w["alice"]), "get_trip", trip_id=w["shared"])
        by_topic = {f["topic"]: f for f in snap["discovery"]}
        assert by_topic["weather"]["attribution"] == {
            "text": "Weather data by Open-Meteo.com", "url": "https://open-meteo.com/",
            "license": "CC BY 4.0"}
        assert by_topic["plugs"]["attribution"] is None

    def test_timeline_tools(client, w):
        tok = _tok(w["alice"])
        types = {t["key"]: t for t in ok(client, tok, "list_activity_types")["types"]}
        assert "dining" in types and any(f["key"] == "when" for f in types["dining"]["fields"])
        a = ok(client, tok, "add_activity", trip_id=w["shared"], type="dining",
               values={"name": "MX Noma", "when": "2027-06-03T19:00", "partySize": "2"},
               traveler_ids=[w["tb"]])
        # D-254: an agent's time is a proposal; the firm time stays empty.
        assert not a["starts_at"] and a["proposed_starts_at"] == "2027-06-03T19:00"
        assert a["traveler_ids"] == [w["tb"]]
        assert a["title"]
        u = ok(client, tok, "update_activity", trip_id=w["shared"], activity_id=a["id"],
               values={"partySize": "4", "address": None}, traveler_ids=[])
        assert u["values"]["name"] == "MX Noma" and u["values"]["partySize"] == "4"
        assert u["traveler_ids"] == []
        good, err = call(client, tok, "add_activity", trip_id=w["shared"], type="dining",
                         values={"name": "x"}, traveler_ids=[999999])
        assert not good and "not travellers on this trip" in err
        good, err = call(client, tok, "add_activity", trip_id=w["shared"], type="spaceship",
                         values={})
        assert not good and "unknown activity type" in err
        assert ok(client, tok, "delete_activity", trip_id=w["shared"], activity_id=a["id"])["ok"]
        with SessionLocal() as s:
            assert s.get(TripActivity, a["id"]) is None

    def test_packing_tools(client, w):
        tok = _tok(w["alice"])
        # 5.0: no packing questionnaire yet → the gate's sentence (SPEC-5 §6.8)
        good, err = call(client, tok, "generate_packing", trip_id=w["shared"])
        assert not good and "Set up your packing profile first" in err and "409" in err
        from planning.runner import answer_questionnaire
        with SessionLocal() as s:
            u = s.get(User, w["alice"])
            answer_questionnaire(s, user_id=u.id, traveler_id=u.traveler_id, answers={
                "style": "neutral", "footwear": "minimal", "clothing": [], "care": [],
                "tech": [], "gear": [], "bags": {}})
            s.commit()
        plan = ok(client, tok, "generate_packing", trip_id=w["shared"])
        assert "items" in plan and any(i["label"] == "Passport" for i in plan["items"])
        item = ok(client, tok, "add_packing_item", trip_id=w["shared"], label="MX bear spray",
                  category="activity", quantity=2)
        assert item["quantity"] == 2 and item["status"] == "draft"
        done = ok(client, tok, "set_packing_status", trip_id=w["shared"], item_id=item["id"],
                  status="packed")
        assert done["status"] == "packed"
        good, _ = call(client, tok, "set_packing_status", trip_id=w["shared"],
                       item_id=item["id"], status="lost")
        assert not good                       # schema rejects it
        # bob can't touch alice's packing line on the same trip
        good, err = call(client, _tok(w["bob"]), "set_packing_status", trip_id=w["shared"],
                         item_id=item["id"], status="removed")
        assert not good and "not found" in err

    def test_journal_tools(client, w):
        tok = _tok(w["alice"])
        e = ok(client, tok, "create_journal_entry", body="MX first day", entry_date="2027-06-01",
               place_label="Banff")
        assert e["source"] == "mcp" and e["trip_id"] is None
        assert ok(client, tok, "get_journal_entry", entry_id=e["id"])["body"] == "MX first day"
        e2 = ok(client, tok, "update_journal_entry", entry_id=e["id"], body="MX first day!")
        assert e2["body"] == "MX first day!" and e2["place_label"] == "Banff"
        e3 = ok(client, tok, "attach_journal_entry", entry_id=e["id"], trip_id=w["shared"])
        assert e3["trip_id"] == w["shared"]
        listed = ok(client, tok, "list_journal_entries", trip_id=w["shared"])["entries"]
        assert [x["id"] for x in listed] == [e["id"]]
        assert ok(client, tok, "attach_journal_entry", entry_id=e["id"], trip_id=None)["trip_id"] is None
        assert ok(client, tok, "list_journal_entries", trip_id=w["shared"])["entries"] == []

    def test_capture_and_review_tools(client, w):
        tok = _tok(w["alice"])
        undated = ok(client, tok, "capture_url",                 # D-210: kept, no date yet
                     url="https://www.google.com/maps/dir/Banff/Lake+Louise")
        with SessionLocal() as s:
            b = s.get(IngestBatch, undated["batch_id"])
            assert b.user_id == w["alice"] and b.payload["capture_context"]["travel_date"] is None
        out = ok(client, tok, "capture_url",
                 url="https://www.google.com/maps/dir/Banff/Lake+Louise",
                 travel_date="2027-06-04", mode="car")
        with SessionLocal() as s:
            assert s.get(IngestBatch, out["batch_id"]).user_id == w["alice"]
        rv = ok(client, tok, "list_review")
        assert "counts" in rv and "items" in rv
        assert w["alice_cap"] in {i["id"] for i in rv["items"]}
        assert ok(client, tok, "get_review_item", item_id=w["alice_cap"])["id"] == w["alice_cap"]
        res = ok(client, tok, "assign_review_item_to_trip", item_id=w["alice_cap"],
                 trip_id=w["shared"])
        assert res["trip_id"] == w["shared"]
        with SessionLocal() as s:
            item = s.get(TravelItem, w["alice_cap"])
            assert item.trip_id == w["shared"] and item.review["trip_pinned"] is True

    def test_capture_url_keeps_a_maps_place_link_as_a_saved_place(client, w, monkeypatch):
        """A place link is no booking: it skips the review queue and needs no date
        (YONDER-200, D-167). Own-only: the other user never sees it."""
        from resolve import place_lookup
        monkeypatch.setattr(place_lookup, "_default_geocoder", lambda: None)
        tok = _tok(w["alice"])
        before = _batch_count(w["alice"])
        out = ok(client, tok, "capture_url",
                 url="https://maps.apple.com/?q=Le+Bernardin&ll=40.7615,-73.9817")
        assert out["outcome"] == "created" and out["saved_place"]["name"] == "Le Bernardin"
        assert "batch_id" not in out and _batch_count(w["alice"]) == before
        with SessionLocal() as s:
            row = s.get(SavedPlace, out["saved_place"]["id"])
            assert row.owner_id == w["alice"] and row.source == "mcp"
        again = ok(client, tok, "capture_url",
                   url="https://maps.apple.com/?q=Le+Bernardin&ll=40.7615,-73.9817")
        assert again["outcome"] == "duplicate" and again["saved_place"]["id"] == out["saved_place"]["id"]
        with SessionLocal() as s:
            assert s.query(SavedPlace).filter(SavedPlace.owner_id == w["bob"]).count() == 0

    def test_saved_place_tools_end_to_end_and_own_only(client, w, monkeypatch):
        """The agent path for pushing a list (YONDER-200): review with dry_run, push,
        push again (nothing doubles), file, and see it from no other account."""
        from resolve import place_lookup
        monkeypatch.setattr(place_lookup, "_default_geocoder", lambda: None)
        alice, bob = _tok(w["alice"]), _tok(w["bob"])
        lst = [{"name": "Café Central", "lat": 48.2102, "lon": 16.3656, "address": "Herrengasse 14",
                "category": "amenity=cafe", "notes": "From list: Vienna"},
               {"name": "Sagrada Família", "lat": 41.4036, "lon": 2.1744},
               {"name": "   "}]                                   # a bad entry
        dry = ok(client, alice, "save_places", places=lst, dry_run=True)
        assert dry["dry_run"] is True and dry["counts"] == {"created": 2, "error": 1}
        assert ok(client, alice, "list_saved_places")["count"] == 0     # a dry run writes nothing
        real = ok(client, alice, "save_places", places=lst)
        assert real["counts"] == {"created": 2, "error": 1}
        assert real["results"][2]["outcome"] == "error" and "name" in real["results"][2]["error"]
        again = ok(client, alice, "save_places", places=lst)             # same list, nothing doubles
        assert again["counts"] == {"duplicate": 2, "error": 1}
        mine = ok(client, alice, "list_saved_places")
        assert mine["count"] == 2
        cafe = next(p for p in mine["places"] if p["name"] == "Café Central")
        assert cafe["activity_type"] == "dining" and cafe["notes"] == "From list: Vienna"
        assert ok(client, bob, "list_saved_places")["count"] == 0
        good, err = call(client, bob, "file_saved_place", place_id=cafe["id"], trip_id=w["shared"])
        assert not good and "404" in err                                 # not bob's
        upd = ok(client, alice, "update_saved_place", place_id=cafe["id"], name="Café Central Wien")
        assert upd["name"] == "Café Central Wien"
        act = ok(client, alice, "file_saved_place", place_id=cafe["id"], trip_id=w["shared"])
        assert act["type"] == "dining" and act["values"]["name"] == "Café Central Wien"
        assert not act["starts_at"]                                      # undated is fine
        good, err = call(client, alice, "file_saved_place", place_id=cafe["id"], trip_id=w["shared"])
        assert not good and "409" in err                                 # a retry never files twice
        # re-sending the list after filing: both are still in the library (D-212)
        later = ok(client, alice, "save_places", places=lst[:2])
        assert later["counts"] == {"duplicate": 2}
        listed = ok(client, alice, "list_saved_places")["places"]
        assert next(p for p in listed if p["id"] == cafe["id"])["trip_ids"] == [w["shared"]]
        sag = next(p for p in listed if p["id"] != cafe["id"])
        assert ok(client, alice, "remove_saved_place", place_id=sag["id"])["ok"] is True
        gone = ok(client, alice, "save_places", places=lst[1:2])
        assert gone["counts"] == {"removed_earlier": 1}                  # removal sticks
        back = ok(client, alice, "save_places", places=lst[1:2], revive=True)
        assert back["counts"] == {"revived": 1}
        with SessionLocal() as s:
            assert s.query(TripActivity).filter(TripActivity.trip_id == w["shared"],
                                                TripActivity.type == "dining").count() >= 1

    def _batch_count(uid):
        with SessionLocal() as s:
            return s.query(IngestBatch).filter(IngestBatch.user_id == uid).count()

    # ------------------------------------------------------------------ Discover research
    def test_save_research_lands_on_callers_discover_only(client, w):
        tok = _tok(w["alice"])
        f = ok(client, tok, "save_research", trip_id=w["shared"], title="Day hikes",
               body_md="- Johnston Canyon\n- Sulphur Skyline",
               sources=[{"title": "Parks Canada", "url": "https://parks.canada.ca/banff"},
                        {"title": "bad", "url": "javascript:alert(1)"}])
        assert f["topic"] == "research" and f["status"] == "draft" and f["place_key"] == "trip"
        assert f["body_md"].startswith("**Day hikes**")
        assert f["sources"] == [{"title": "Parks Canada", "url": "https://parks.canada.ca/banff"}]
        # upsert on (trip, user, topic, place)
        f2 = ok(client, tok, "save_research", trip_id=w["shared"], title="Day hikes v2",
                body_md="- Plain of Six Glaciers")
        assert f2["id"] == f["id"] and "v2" in f2["body_md"]
        assert f2["data"]["history"][0]["title"] == "Day hikes"
        with SessionLocal() as s:              # the person approves it on Discover…
            s.get(DiscoveryFinding, f["id"]).status = "approved"
            s.commit()
        # …and a later refresh (a concert got announced) still supersedes it —
        # research is never locked in place; the approved version becomes history.
        f3 = ok(client, tok, "save_research", trip_id=w["shared"], title="Day hikes v3",
                body_md="- new concert announced")
        assert f3["id"] == f["id"] and f3["status"] == "draft" and "v3" in f3["body_md"]
        hist = f3["data"]["history"]
        assert [h["status"] for h in hist] == ["approved", "draft"]
        assert "v2" in hist[0]["body_md"] and "Johnston" in hist[1]["body_md"]
        with SessionLocal() as s:
            from app.trips.routes import _finding_view
            view = _finding_view(s.get(DiscoveryFinding, f["id"]))
            assert len(view["history"]) == 2 and view["history"][0]["status"] == "approved"
        from discover.policy import HISTORY_KEPT as RESEARCH_HISTORY_KEPT
        for i in range(RESEARCH_HISTORY_KEPT + 2):
            last = ok(client, tok, "save_research", trip_id=w["shared"], title=f"r{i}", body_md="x")
        assert len(last["data"]["history"]) == RESEARCH_HISTORY_KEPT
        city = ok(client, tok, "save_research", trip_id=w["shared"], title="Banff food",
                  body_md="x", place_key="CA:Banff")
        assert city["id"] != f["id"]
        with SessionLocal() as s:
            rows = s.query(DiscoveryFinding).filter_by(trip_id=w["shared"], topic="research").all()
            assert {r.user_id for r in rows} == {w["alice"]}
            assert {r.resolver for r in rows} == {"agent"}
            assert {r.data["agent"] for r in rows} == {"mcp test"}   # the PAT's name
            from app.trips.routes import _discovery_context
            groups = _discovery_context(s, w["shared"], w["alice"])["discovery_topics"]
            research = next(g for g in groups if g["topic"] == "research")
            assert research["label"] == "Research (AI agents)"
            assert research["findings"][0]["agent"] == "mcp test"
            assert all(not v["rerunnable"] for v in research["findings"])
            assert not any(g["topic"] == "research" for g in
                           _discovery_context(s, w["shared"], w["bob"])["discovery_topics"])
        mine = ok(client, tok, "get_trip", trip_id=w["shared"])["discovery"]
        assert {d["id"] for d in mine} >= {f["id"], city["id"]}
        # bob travels on the same trip but sees none of it
        theirs = ok(client, _tok(w["bob"]), "get_trip", trip_id=w["shared"])["discovery"]
        assert not any(d["topic"] == "research" for d in theirs)

    def test_research_survives_a_discover_run(client, w):
        tok = _tok(w["alice"])
        f = ok(client, tok, "save_research", trip_id=w["shared"], title="Keep me", body_md="x")
        from discover.runner import _prune_stale_drafts
        with SessionLocal() as s:
            _prune_stale_drafts(s, w["shared"], set(), w["alice"])
            s.commit()
            assert s.get(DiscoveryFinding, f["id"]) is not None

    def test_itinerary_note_has_its_own_slot(client, w):
        # YONDER-407: research_itinerary saves its plan under place "itinerary",
        # so it never supersedes the whole-trip research, nor is it swept as a
        # place that left the trip.
        tok = _tok(w["alice"])
        trip = ok(client, tok, "save_research", trip_id=w["shared"], title="Day hikes",
                  body_md="x")
        plan = ok(client, tok, "save_research", trip_id=w["shared"], title="Day-by-day plan",
                  body_md="### Day 1\n- 9:30 AM museum", place_key="itinerary")
        again = ok(client, tok, "save_research", trip_id=w["shared"], title="Day-by-day plan",
                   body_md="### Day 1\n- 10:00 AM museum", place_key="itinerary")
        assert plan["id"] != trip["id"] and again["id"] == plan["id"]
        from discover.runner import _prune_stale_drafts
        with SessionLocal() as s:
            _prune_stale_drafts(s, w["shared"], set(), w["alice"])
            s.commit()
            assert "Day hikes" in s.get(DiscoveryFinding, trip["id"]).body_md
            assert "10:00 AM" in s.get(DiscoveryFinding, plan["id"]).body_md

    def test_research_api_endpoint(client, w):
        tok = _tok(w["alice"])
        r = client.post(f"/api/v1/trips/{w['shared']}/findings",
                        headers={"Authorization": f"Bearer {tok}"},
                        json={"title": "Via API", "body_md": "hello"})
        assert r.status_code == 201 and r.json()["topic"] == "research"
        assert r.json()["agent"] == "mcp test"
        r = client.post(f"/api/v1/trips/{w['shared']}/findings",
                        headers={"Authorization": f"Bearer {tok}"},
                        json={"title": " ", "body_md": "hello"})
        assert r.status_code == 400

    # ------------------------------------------------------------------ scoping
    def test_expense_tools(client, w):
        """SPEC-10: alice and bob split on their shared trip; bob settles up."""
        alice, bob = _tok(w["alice"]), _tok(w["bob"])
        t = w["shared"]
        e = ok(client, alice, "add_expense", trip_id=t, amount="90", currency="EUR",
               payer_id=w["ta"], title="Ferry", category="transport")
        assert [s["amount"] for s in e["shares"]] == ["45", "45"]
        ov = ok(client, bob, "list_expenses", trip_id=t)
        assert ov["transfers"] == [{"from_id": w["tb"], "from_name": "MX Bob",
                                    "to_id": w["ta"], "to_name": "MX Alice", "amount": "45"}]
        ok(client, bob, "record_settlement", trip_id=t, from_id=w["tb"], to_id=w["ta"],
           amount="45")
        assert ok(client, alice, "list_expenses", trip_id=t)["transfers"] == []
        good, err = call(client, alice, "add_expense", trip_id=t, amount="10",
                         currency="EUR", payer_id=w["ta"], shares={str(w["ta"]): "3"})
        assert not good and "add up to 3" in err
        c = ok(client, bob, "comment_on_expense", trip_id=t, expense_id=e["id"],
               body="Was the return leg in this?")
        assert c["body"] == "Was the return leg in this?"
        seen = ok(client, alice, "list_expenses", trip_id=t)["expenses"]
        assert [x["comments"][0]["body"] for x in seen if x["id"] == e["id"]] == [c["body"]]
        assert ok(client, alice, "delete_expense", trip_id=t, expense_id=e["id"])["ok"]
        # Planned costs: the budget kit's tool drafts them; they stay out of settle-up.
        before = ok(client, bob, "list_expenses", trip_id=t)["transfers"]
        good, err = call(client, alice, "save_budget", trip_id=t, items=[
            {"title": "Ferry tickets", "category": "transport", "amount": "40",
             "currency": "EUR"}])
        assert not good and "traveler_ids" in err               # must say who it's for
        out = ok(client, alice, "save_budget", trip_id=t, items=[
            {"title": "Ferry tickets", "category": "transport", "amount": "40",
             "currency": "EUR", "traveler_ids": [w["ta"]]}])
        assert out["counts"] == {"drafted": 1}
        assert out["plan"]["drafts"] == "40" and out["plan"]["items"][0]["status"] == "draft"
        assert ok(client, bob, "list_expenses", trip_id=t)["plan"]["items"] == []   # not his
        assert ok(client, bob, "list_expenses", trip_id=t)["transfers"] == before
        assert ok(client, alice, "delete_budget_item", trip_id=t,
                  item_id=out["plan"]["items"][0]["id"])["ok"]

    def test_gap_tools_costs_packing_journal_documents(client, w, monkeypatch):
        """YONDER-410: the tools that close the MCP gaps where /api/v1 already
        worked, with the API's rules (own comments, own packing, own journal)."""
        from decimal import Decimal

        from app import rates
        monkeypatch.setattr(rates, "fetch", lambda frm, to, day: (Decimal("0.5"), day))
        alice, bob = _tok(w["alice"]), _tok(w["bob"])
        t = w["shared"]
        # costs: correct an expense, switch currency, fetch a rate
        e = ok(client, alice, "add_expense", trip_id=t, amount="90", currency="EUR",
               payer_id=w["ta"], title="Ferry", category="transport")
        e = ok(client, alice, "update_expense", trip_id=t, expense_id=e["id"], amount="60",
               title="Ferry (one way)")
        assert e["title"] == "Ferry (one way)" and [s["amount"] for s in e["shares"]] == ["30", "30"]
        e = ok(client, alice, "update_expense", trip_id=t, expense_id=e["id"],
               shares={str(w["ta"]): "40", str(w["tb"]): "20"})
        assert sorted(s["amount"] for s in e["shares"]) == ["20", "40"]
        out = ok(client, alice, "set_trip_currency", trip_id=t, currency="CAD")
        assert out["currency"] == "CAD"
        r = ok(client, alice, "refresh_rate", trip_id=t, code="EUR", date="2027-06-02")
        assert r["rate"]["currency"] == "EUR" and r["rate"]["quote"] == "CAD"
        # comments: only your own can be deleted
        c = ok(client, bob, "comment_on_expense", trip_id=t, expense_id=e["id"], body="ok?")
        good, _ = call(client, alice, "delete_expense_comment", trip_id=t, expense_id=e["id"],
                       comment_id=c["id"])
        assert not good
        assert ok(client, bob, "delete_expense_comment", trip_id=t, expense_id=e["id"],
                  comment_id=c["id"])["ok"]
        seen = ok(client, alice, "list_expenses", trip_id=t)["expenses"]
        assert next(x for x in seen if x["id"] == e["id"])["comments"] == []
        # budget: edit a draft, then keep it
        plan = ok(client, alice, "save_budget", trip_id=t, items=[
            {"title": "Ferry tickets", "category": "transport", "amount": "40",
             "currency": "EUR", "traveler_ids": [w["ta"]]}])["plan"]
        bid = plan["items"][0]["id"]
        assert ok(client, alice, "update_budget_item", trip_id=t, item_id=bid,
                  keep=True)["status"] == "kept"           # kept as drafted
        b = ok(client, alice, "update_budget_item", trip_id=t, item_id=bid, amount="45")
        assert b["amount"] == "45" and b["status"] == "kept"
        # packing: rename, quantity, bag; never someone else's line
        item = ok(client, alice, "add_packing_item", trip_id=t, label="MX socks")
        item = ok(client, alice, "update_packing_item", trip_id=t, item_id=item["id"],
                  label="MX wool socks", quantity=3, bag="carry_on")
        assert (item["label"], item["quantity"], item["bag"]) == ("MX wool socks", 3, "carry_on")
        good, err = call(client, bob, "update_packing_item", trip_id=t, item_id=item["id"],
                         label="hijacked")
        assert not good and "not found" in err
        # journal: duplicate onto a trip, then delete; never someone else's
        j = ok(client, alice, "create_journal_entry", body="MX ferry day", entry_date="2027-06-02")
        copy = ok(client, alice, "duplicate_journal_entry", entry_id=j["id"], trip_id=t)
        assert copy["id"] != j["id"] and copy["trip_id"] == t and copy["body"] == "MX ferry day"
        good, _ = call(client, bob, "delete_journal_entry", entry_id=j["id"])
        assert not good
        assert ok(client, alice, "delete_journal_entry", entry_id=copy["id"])["ok"]
        assert [x["id"] for x in ok(client, alice, "list_journal_entries")["entries"]] == [j["id"]]
        # documents: the list is the caller's own; an unknown or someone else's id is 404
        docs = ok(client, alice, "list_documents")
        assert "enabled" in docs and docs["documents"] == []
        good, err = call(client, alice, "delete_document", doc_id="no-such-file")
        assert not good and "404" in err

    def test_private_trip_unreachable_through_every_tool(client, w):
        tok = _tok(w["alice"])
        p = w["private"]
        attempts = [
            ("get_trip", {"trip_id": p}),
            ("update_trip", {"trip_id": p, "name": "hacked"}),
            ("add_activity", {"trip_id": p, "type": "note", "values": {"title": "x"}}),
            ("delete_activity", {"trip_id": p, "activity_id": w["act"]}),
            ("generate_packing", {"trip_id": p}),
            ("add_packing_item", {"trip_id": p, "label": "x"}),
            # YONDER-410
            ("update_expense", {"trip_id": p, "expense_id": "x", "title": "hacked"}),
            ("set_trip_currency", {"trip_id": p, "currency": "USD"}),
            ("refresh_rate", {"trip_id": p, "code": "USD"}),
            ("update_budget_item", {"trip_id": p, "item_id": "x", "amount": "1"}),
            ("delete_expense_comment", {"trip_id": p, "expense_id": "x", "comment_id": "x"}),
            ("update_packing_item", {"trip_id": p, "item_id": "x", "label": "x"}),
            ("duplicate_journal_entry", {"entry_id": w["bob_note"], "trip_id": None}),
            ("delete_journal_entry", {"entry_id": w["bob_note"]}),
            ("save_research", {"trip_id": p, "title": "x", "body_md": "y"}),
            ("create_journal_entry", {"body": "x", "trip_id": p}),
            ("assign_review_item_to_trip", {"item_id": w["alice_cap"], "trip_id": p}),
            ("get_journal_entry", {"entry_id": w["bob_note"]}),
            ("update_journal_entry", {"entry_id": w["bob_note"], "body": "hacked"}),
            ("get_review_item", {"item_id": w["admin_cap"]}),
            ("list_expenses", {"trip_id": p}),
            ("add_expense", {"trip_id": p, "amount": "5", "currency": "EUR",
                             "payer_id": w["ta"]}),
            ("record_settlement", {"trip_id": p, "from_id": w["ta"], "to_id": w["tb"],
                                   "amount": "5"}),
            ("list_trip_travelers", {"trip_id": p}),
            ("add_trip_traveler", {"trip_id": p, "traveler_id": w["ta"]}),
            ("remove_trip_traveler", {"trip_id": p, "traveler_id": w["tb"]}),
        ]
        for name, args in attempts:
            good, err = call(client, tok, name, **args)
            assert not good and "404" in err, (name, err)
        with SessionLocal() as s:
            assert s.get(Trip, p).name == "MX Bob Private"
            assert s.get(JournalEntry, w["bob_note"]).body == "mx bob diary"
            assert s.query(DiscoveryFinding).filter_by(trip_id=p).count() == 0
        assert "mx bob diary" not in json.dumps(ok(client, tok, "list_journal_entries"))

    def test_admin_does_not_see_opted_out_data(client, w):
        tok = _tok(w["admin"])
        names = {t["name"] for t in ok(client, tok, "list_trips")["trips"]}
        # Carol shares with admins: her trip stays out of the admin's own
        # list (D-267) but opens; Bob opted out, so his doesn't.
        assert "MX Carol" not in names and "MX Bob Private" not in names
        good, _ = call(client, tok, "get_trip", trip_id=w["carols"])
        assert good
        good, err = call(client, tok, "get_trip", trip_id=w["private"])
        assert not good and "404" in err
        good, err = call(client, tok, "get_journal_entry", entry_id=w["bob_note"])
        assert not good

    def test_support_access_is_read_only_over_mcp(client, w):
        """D-211: carol lets admins look. Over MCP the admin can read her trip and
        capture, but every write is refused, and her journal never shows."""
        with SessionLocal() as s:
            cap = TravelItem(owner_id=w["carol"], canonical_key="mx:carolcap", source={},
                             status={})
            note = JournalEntry(owner_id=w["carol"], entry_date="2027-06-01",
                                body="mx carol diary", source="web")
            s.add_all([cap, note]); s.commit()
            cap_id, note_id = cap.id, note.id
        try:
            tok = _tok(w["admin"])
            trip = ok(client, tok, "get_trip", trip_id=w["carols"])
            assert trip["trip"]["my_role"] == "viewer"
            good, err = call(client, tok, "update_trip", trip_id=w["carols"], name="hijacked")
            assert not good and "403" in err
            good, err = call(client, tok, "add_activity", trip_id=w["carols"], type="note",
                             values={"title": "x"})
            assert not good and "403" in err
            # the roster too: a viewer sees nobody to add and can't add anyone
            assert ok(client, tok, "list_trip_travelers", trip_id=w["carols"])["available"] == []
            good, err = call(client, tok, "add_trip_traveler", trip_id=w["carols"],
                             name="MX Sneaky Guest")
            assert not good and "403" in err
            assert ok(client, tok, "get_review_item", item_id=cap_id)
            good, err = call(client, tok, "assign_review_item_to_trip", item_id=cap_id,
                             trip_id=w["carols"])
            assert not good and "403" in err
            good, err = call(client, tok, "get_journal_entry", entry_id=note_id)
            assert not good
            assert "mx carol diary" not in json.dumps(ok(client, tok, "list_journal_entries"))
            with SessionLocal() as s:
                assert s.get(Trip, w["carols"]).name == "MX Carol"
                assert s.get(TravelItem, cap_id).trip_id is None
        finally:
            with SessionLocal() as s:
                s.query(TravelItem).filter_by(id=cap_id).delete()
                s.query(JournalEntry).filter_by(id=note_id).delete()
                s.commit()

    def test_assign_uses_filing_rule_tool_and_api(client, w):
        """An admin can SEE carol's trip (she shares) but must not file their own
        capture into it — the web picker's filing rule, now on the API + MCP."""
        tok = _tok(w["admin"])
        good, err = call(client, tok, "assign_review_item_to_trip", item_id=w["admin_cap"],
                         trip_id=w["carols"])
        assert not good and "403" in err
        r = client.post(f"/api/v1/review/{w['admin_cap']}/assign-trip",
                        headers={"Authorization": f"Bearer {tok}"},
                        json={"trip_id": w["carols"]})
        assert r.status_code == 403
        with SessionLocal() as s:
            assert s.get(TravelItem, w["admin_cap"]).trip_id is None
        # a trip the user travels on (not owner) is fine
        bob = _tok(w["bob"])
        with SessionLocal() as s:
            s.add(TravelItem(owner_id=w["bob"], canonical_key="mx:bobcap", source={}, status={}))
            s.commit()
            bob_cap = s.query(TravelItem).filter_by(canonical_key="mx:bobcap").one().id
        assert ok(client, bob, "assign_review_item_to_trip", item_id=bob_cap,
                  trip_id=w["shared"])["trip_id"] == w["shared"]

    # ------------------------------------------------------------------ Discover: lock + external writes
    def _local_finding(trip_id, uid, topic, place_key, status="draft", body="local body"):
        with SessionLocal() as s:
            f = DiscoveryFinding(trip_id=trip_id, user_id=uid, topic=topic, scope="country",
                                 place_key=place_key, status=status, body_md=body,
                                 resolver="llm")
            s.add(f)
            s.commit()
            return f.id

    def test_agent_updates_standard_topic_and_local_run_leaves_it(client, w):
        tok = _tok(w["alice"])
        fid = _local_finding(w["shared"], w["alice"], "food", "CA", status="approved",
                             body="local food (approved)")
        f = ok(client, tok, "save_research", trip_id=w["shared"], topic="food",
               place_key="CA", title="Where to eat", body_md="- Farm & Fire")
        assert f["id"] == fid and f["external"] and not f["locked"] and f["status"] == "draft"
        assert f["data"]["history"][0]["body_md"] == "local food (approved)"
        with SessionLocal() as s:
            from discover import policy
            assert not policy.local_run_may_replace(s.get(DiscoveryFinding, fid))
        good, err = call(client, tok, "save_research", trip_id=w["shared"], topic="food",
                         title="x", body_md="y")
        assert not good and "place_key is required" in err
        good, _ = call(client, tok, "save_research", trip_id=w["shared"], topic="weather",
                       place_key="CA", title="x", body_md="y")
        assert not good                               # schema: weather isn't agent-writable
        r = client.post(f"/api/v1/trips/{w['shared']}/findings",
                        headers={"Authorization": f"Bearer {tok}"},
                        json={"topic": "currency", "place_key": "CA", "title": "x", "body_md": "y"})
        assert r.status_code == 400

    def test_lock_is_absolute_for_agents(client, w):
        tok = _tok(w["alice"])
        fid = _local_finding(w["shared"], w["alice"], "visa", "CA", status="approved",
                             body="eTA required — checked")
        snap = ok(client, tok, "get_trip", trip_id=w["shared"])
        mine = next(d for d in snap["discovery"] if d["id"] == fid)
        assert mine["locked"] is True and mine["external"] is False
        good, err = call(client, tok, "save_research", trip_id=w["shared"], topic="visa",
                         place_key="CA", title="Visa", body_md="changed")
        assert not good and "409" in err and "locked" in err
        with SessionLocal() as s:
            assert s.get(DiscoveryFinding, fid).body_md == "eTA required — checked"

    def test_web_lock_unlock_and_edit_keeps_history(client, w):
        fid = _local_finding(w["shared"], None, "visa", "CA")
        wid = _local_finding(w["shared"], None, "weather", "CA")
        with SessionLocal() as s:           # a finding with earlier versions
            f = s.get(DiscoveryFinding, fid)
            f.data = {"history": [{"body_md": "older", "status": "draft"}]}
            s.commit()
        r = client.post(f"/trips/{w['shared']}/finding/{fid}/lock", data={"lock": "1"})
        assert r.status_code == 200 and r.headers.get("hx-refresh") == "true"
        with SessionLocal() as s:
            assert s.get(DiscoveryFinding, fid).status == "approved"
        page = client.get(f"/trips/{w['shared']}").text
        assert "locked</span>" in page and "rd-ico" in page and "Unlock" in page
        client.post(f"/trips/{w['shared']}/finding/{fid}/lock", data={"lock": "0"})
        with SessionLocal() as s:
            assert s.get(DiscoveryFinding, fid).status == "draft"
        assert client.post(f"/trips/{w['shared']}/finding/{wid}/lock",
                           data={"lock": "1"}).status_code == 400   # weather never locks
        client.post(f"/trips/{w['shared']}/finding/{fid}/edit", data={"body": "my edit"})
        with SessionLocal() as s:
            f = s.get(DiscoveryFinding, fid)
            assert f.status == "edited" and f.data["history"][0]["body_md"] == "older"

    # ------------------------------------------------------------------ Discovery 2.0 (4.5)
    _GUIDE = [
        {"kind": "restaurant", "name": "Dar Yacout", "address": "79 Sidi Ahmed Soussi",
         "what_to_get": "Pastilla", "price_tier": 4, "source_url": "https://ex.com/yacout"},
        {"kind": "cafe", "name": "Café Meskel", "what_to_get": "Camel burger",
         "sources": [{"title": "Clock", "url": "https://ex.com/clock"}]},
    ]

    def _items(trip_id, uid):
        with SessionLocal() as s:
            return {i.name: (i.origin, i.agent, i.hidden, i.activity_id, i.what_to_get)
                    for i in s.query(DiscoveryItem).filter_by(trip_id=trip_id, user_id=uid)}

    def test_city_guide_saves_summary_and_rows(client, w):
        tok = _tok(w["alice"])
        f = ok(client, tok, "save_city_guide", trip_id=w["shared"], topic="food",
               place_key="ET:Harar", summary_md="Eat near Piassa.", items=_GUIDE)
        assert f["external"] and f["data"]["summary"] == "Eat near Piassa."
        assert f["body_md"].startswith("**Harar — food & drink**")
        rows = _items(w["shared"], w["alice"])
        assert rows["Dar Yacout"] == ("agent", "mcp test", False, None, "Pastilla")
        snap = ok(client, tok, "get_trip", trip_id=w["shared"])
        assert {i["name"] for i in snap["discovery_items"]} == {"Dar Yacout", "Café Meskel"}

    def test_city_guide_replace_keeps_touched_rows_and_add_mode(client, w):
        tok = _tok(w["alice"])
        ok(client, tok, "save_city_guide", trip_id=w["shared"], topic="food",
           place_key="ET:Harar", summary_md="v1", items=_GUIDE)
        with SessionLocal() as s:
            s.query(DiscoveryItem).filter_by(name="Café Meskel").update({"hidden": True})
            s.commit()
        # replace: Dar Yacout (untouched) drops, hidden Café Meskel stays hidden
        ok(client, tok, "save_city_guide", trip_id=w["shared"], topic="food",
           place_key="ET:Harar", summary_md="v2",
           items=[{"kind": "bar", "name": "Kabana"}, {"kind": "cafe", "name": "cafe meskel"}])
        rows = _items(w["shared"], w["alice"])
        assert set(rows) == {"Kabana", "cafe meskel"} and rows["cafe meskel"][2] is True
        # add mode keeps what's there
        ok(client, tok, "save_city_guide", trip_id=w["shared"], topic="food",
           place_key="ET:Harar", summary_md="v3", replace_items=False,
           items=[{"kind": "pub", "name": "Le Salama"}])
        assert set(_items(w["shared"], w["alice"])) == {"Kabana", "cafe meskel", "Le Salama"}

    def test_city_guide_validation(client, w):
        tok = _tok(w["alice"])
        good, err = call(client, tok, "save_city_guide", trip_id=w["shared"], topic="food",
                         place_key="ET:Gondar", summary_md="x", items=[{"kind": "event", "name": "X"}])
        assert not good and "kind must be one of" in err
        good, err = call(client, tok, "save_city_guide", trip_id=w["shared"], topic="events",
                         place_key="ET:Gondar", summary_md="x",
                         items=[{"kind": "event", "name": "Fest", "starts_on": "next Friday"}])
        assert not good and "starts_on must be" in err
        r = client.post(f"/api/v1/trips/{w['shared']}/findings",
                        headers={"Authorization": f"Bearer {tok}"},
                        json={"topic": "safety", "place_key": "MA", "title": "x", "body_md": "y",
                              "items": [{"kind": "event", "name": "x"}]})
        assert r.status_code == 400 and "only for the food and events" in r.text

    def test_add_item_to_timeline(client, w):
        tok = _tok(w["alice"])
        ok(client, tok, "save_city_guide", trip_id=w["shared"], topic="events",
           place_key="ET:Harar", summary_md="What's on",
           items=[{"kind": "event", "name": "Film festival", "starts_on": "2026-10-14",
                   "venue": "Jemaa el-Fnaa"},
                  {"kind": "activity", "name": "Hammam", "duration": "2 h",
                   "address": "Example Rd"}])
        ok(client, tok, "save_city_guide", trip_id=w["shared"], topic="food",
           place_key="ET:Harar", summary_md="Eat", items=_GUIDE)
        snap = ok(client, tok, "get_trip", trip_id=w["shared"])
        ids = {i["name"]: i["id"] for i in snap["discovery_items"]}
        fest = ok(client, tok, "add_item_to_timeline", trip_id=w["shared"],
                  item_id=ids["Film festival"])
        assert fest["type"] == "event" and fest["proposed_starts_at"] == "2026-10-14T09:00"
        assert not fest["starts_at"]                       # D-254: proposed, not firm
        assert fest["values"]["venue"] == "Jemaa el-Fnaa"
        food = ok(client, tok, "add_item_to_timeline", trip_id=w["shared"],
                  item_id=ids["Dar Yacout"], starts_at="2026-10-15T20:00")
        assert food["type"] == "dining" and "What to get: Pastilla" in food["values"]["notes"]
        assert food["values"]["mapLink"].startswith("https://www.google.com/maps/search/")
        hammam = ok(client, tok, "add_item_to_timeline", trip_id=w["shared"],
                    item_id=ids["Hammam"], starts_at="2026-10-16T10:00")
        assert hammam["type"] == "tour" and hammam["values"]["duration"] == "2 h"
        assert _items(w["shared"], w["alice"])["Dar Yacout"][3] == food["id"]
        good, err = call(client, tok, "add_item_to_timeline", trip_id=w["shared"],
                         item_id=ids["Dar Yacout"])
        assert not good and "already on the timeline" in err
        # someone else's item is not theirs to schedule
        bob_tok = _tok(w["bob"])
        good, _ = call(client, bob_tok, "add_item_to_timeline", trip_id=w["shared"],
                       item_id=ids["Hammam"])
        assert not good

    def test_save_phrases(client, w):
        tok = _tok(w["alice"])
        f = ok(client, tok, "save_phrases", trip_id=w["shared"], place_key="ET:Harar",
               register_summary="Warm and formal with elders.",
               greetings=[{"phrase": "Salam", "meaning": "Hello", "pronunciation": "sa-LAAM",
                           "note": "everyone"}],
               expressions=[{"phrase": "La, shukran", "meaning": "No, thank you"}],
               etiquette=["Use your right hand"])
        assert f["topic"] == "language_local" and f["external"]
        assert f["data"]["greetings"][0]["phrase"] == "Salam"
        assert "### How locals greet" in f["body_md"] and "sa-LAAM" in f["body_md"]
        with SessionLocal() as s:
            s.get(DiscoveryFinding, f["id"]).status = "approved"      # locks it
            s.commit()
        good, err = call(client, tok, "save_phrases", trip_id=w["shared"],
                         place_key="ET:Harar", register_summary="changed")
        assert not good and "locked" in err
        good, _ = call(client, tok, "save_research", trip_id=w["shared"], topic="language",
                       place_key="MA", title="x", body_md="y")
        assert not good                     # the national language stays local

    def test_discovery_profile_is_the_callers_own(client, w):
        from app.models import DiscoveryProfile
        with SessionLocal() as s:
            alice = s.get(User, w["alice"])
            s.query(DiscoveryProfile).filter_by(traveler_id=alice.traveler_id).delete()
            s.add(DiscoveryProfile(traveler_id=alice.traveler_id, values={
                "food": {"dietary_restrictions": ["vegetarian"], "cuisine_dislikes": ["sushi"],
                         "allergies": "peanuts", "budget_ceiling": 2},
                "drink": {"interests": ["craft_beer"]},
                "activity": {"interests": ["museums"]},
                "practical": {"mobility": "moderate"}}))
            s.commit()
            tid = alice.traveler_id
        try:
            p = ok(client, _tok(w["alice"]), "get_discovery_profile")
            assert p["food"]["dietary_restrictions"] == [{"key": "vegetarian", "label": "Vegetarian"}]
            assert p["food"]["avoid_cuisines"] == ["Sushi"] and p["food"]["allergies"] == "peanuts"
            assert p["food"]["budget_ceiling"] == {"tier": 2, "label": "$$"}
            assert p["drink"]["interests"][0]["label"] == "Craft beer"
            assert p["practical"]["mobility"]["key"] == "moderate"
            assert p["blank"] is False and "Constraint-first" in p["how_to_use"]
            snap = ok(client, _tok(w["alice"]), "get_trip", trip_id=w["shared"])
            assert snap["discovery_profile"]["food"]["avoid_cuisines"] == ["Sushi"]
            # bob travels on the same trip but sees only his own (blank) profile
            bob = ok(client, _tok(w["bob"]), "get_trip", trip_id=w["shared"])
            assert bob["discovery_profile"]["blank"] is True
            assert bob["discovery_profile"]["food"]["avoid_cuisines"] == []
        finally:
            with SessionLocal() as s:
                s.query(DiscoveryProfile).filter_by(traveler_id=tid).delete()
                s.commit()

    # ------------------------------------------------------------------ research kits (4.5, YONDER-170)
    def test_heads_up_event_flag(client, w):
        tok = _tok(w["alice"])
        ok(client, tok, "save_city_guide", trip_id=w["shared"], topic="events",
           place_key="ET:Mekele", summary_md="x",
           items=[{"kind": "event", "name": "Rail strike", "starts_on": "2026-10-15",
                   "heads_up": True},
                  {"kind": "activity", "name": "Kasbah walk", "heads_up": True}])
        snap = ok(client, tok, "get_trip", trip_id=w["shared"])
        by = {i["name"]: i for i in snap["discovery_items"] if i["place_key"] == "ET:Mekele"}
        assert by["Rail strike"]["extra"] == {"heads_up": True}
        assert not by["Kasbah walk"]["extra"]          # only events can be heads-ups

    def test_research_kits_as_prompts(client, w):
        tok = _tok(w["alice"])
        r = _rpc(client, tok, "prompts/list")
        assert r.status_code == 200, r.text
        names = {p["name"]: p for p in r.json()["result"]["prompts"]}
        assert {"research_food_and_drink", "research_events_and_activities",
                "research_local_phrases", "research_safety_and_transport",
                "research_visa_and_entry", "research_trip_budget",
                "research_itinerary"} <= set(names)
        args = {a["name"]: a.get("required") for a in names["research_food_and_drink"]["arguments"]}
        assert args["trip_id"] is True and not args.get("place_key")
        r = _rpc(client, tok, "prompts/get", {"name": "research_food_and_drink",
                                               "arguments": {"trip_id": "T1", "place_key": "ET:Gondar"}})
        text = r.json()["result"]["messages"][0]["content"]["text"]
        assert "`T1`" in text and "`ET:Gondar`" in text and "save_city_guide" in text
        assert "name: rundere-" not in text            # skill header stripped

    def test_research_kits_api(client, w):
        import io, zipfile
        h = {"authorization": f"Bearer {_tok(w['alice'])}"}
        assert client.get("/api/v1/research-kits").status_code == 401
        kits = client.get("/api/v1/research-kits", headers=h).json()
        by = {k["slug"]: k for k in kits}
        assert set(by) >= {"food-and-drink", "events-and-activities", "local-phrases",
                           "safety-and-transport", "visa-and-entry", "trip-budget",
                           "itinerary"}
        assert by["local-phrases"]["mcp_prompt"] == "research_local_phrases"
        assert by["food-and-drink"]["name"] == "rundere-food-and-drink"
        one = client.get("/api/v1/research-kits/events-and-activities", headers=h).json()
        assert one["skill_md"].startswith("---\nname: rundere-events-and-activities")
        z = client.get("/api/v1/research-kits/food-and-drink.zip", headers=h)
        assert z.status_code == 200 and z.headers["content-type"] == "application/zip"
        assert zipfile.ZipFile(io.BytesIO(z.content)).namelist() == ["rundere-food-and-drink/SKILL.md"]
        assert client.get("/api/v1/research-kits/nope", headers=h).status_code == 404
        assert client.get("/api/v1/research-kits/..%2Fapp.zip", headers=h).status_code == 404

    # ------------------------------------------------------------------ skills over MCP (5.1, D-262)
    def test_skills_over_mcp(client, w):
        import hashlib
        import yaml
        from app import research_kits
        tok = _tok(w["alice"])
        # The extension is declared on the 2026-07-28 handshake (SEP-2640)…
        meta = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientInfo": {"name": "t", "version": "1"},
                "io.modelcontextprotocol/clientCapabilities": {}}

        def modern(method, params=None):
            return _rpc(client, tok, method, {**(params or {}), "_meta": meta},
                        headers={"mcp-protocol-version": "2026-07-28", "mcp-method": method})
        caps = modern("server/discover").json()["result"]["capabilities"]
        assert caps["extensions"]["io.modelcontextprotocol/skills"] == {}   # no directoryRead
        assert "resources" in caps
        listed = modern("skills/list").json()["result"]
        # …and an older client that never asks still gets the same answer.
        assert _rpc(client, tok, "skills/list").json()["result"]["skills"] == listed["skills"]
        assert listed["resultType"] == "complete" and listed["cacheScope"] == "public"
        by = {s["frontmatter"]["name"]: s for s in listed["skills"]}
        # every kit and guide in the repo, and nothing else
        assert set(by) == {k.name for k in research_kits.all_skills()}
        assert {"rundere-itinerary", "rundere-planning", "rundere-preferences",
                "rundere-packing", "rundere-saved-places"} <= set(by)
        for kit in research_kits.all_skills():
            s = by[kit.name]
            assert s["uri"] == f"skill://rundere/{kit.name}/SKILL.md"
            # the header is the SKILL.md's own YAML, exactly (a host checks it)
            assert s["frontmatter"] == yaml.safe_load(kit.text.split("---\n")[1])
            md = _rpc(client, tok, "resources/read", {"uri": s["uri"]}).json()["result"]
            raw = md["contents"][0]["text"].encode()
            assert md["contents"][0]["text"] == kit.text
            assert s["resources"][0] == {"uri": s["uri"], "size": len(raw),
                                         "digest": "sha256:" + hashlib.sha256(raw).hexdigest()}
        got = _rpc(client, tok, "skills/get",
                   {"uri": "skill://rundere/rundere-packing/SKILL.md"}).json()["result"]
        assert got["skill"] == by["rundere-packing"]
        bad = _rpc(client, tok, "skills/get", {"uri": "skill://rundere/nope/SKILL.md"}).json()
        assert bad["error"]["code"] == -32602
        # the same for everyone: no user, trip or token in what's served
        other = _rpc(client, _tok(w["bob"]), "skills/list").json()["result"]
        assert other["skills"] == listed["skills"]
        assert not any(x in json.dumps(listed) for x in (w["shared"], "traveller@", "Bearer"))
        # guides are skills and zips, never research_* prompts
        prompts = {p["name"] for p in _rpc(client, tok, "prompts/list").json()["result"]["prompts"]}
        assert "research_itinerary" in prompts and not any("packing" in p for p in prompts)

    def test_skills_api(client, w):
        import io, zipfile
        h = {"authorization": f"Bearer {_tok(w['alice'])}"}
        assert client.get("/api/v1/skills").status_code == 401
        by = {s["slug"]: s for s in client.get("/api/v1/skills", headers=h).json()}
        assert by["packing"]["kind"] == "guide" and by["packing"]["mcp_prompt"] is None
        assert by["itinerary"]["mcp_prompt"] == "research_itinerary"
        assert by["planning"]["mcp_skill"] == "skill://rundere/rundere-planning/SKILL.md"
        z = client.get("/api/v1/skills/saved-places.zip", headers=h)
        assert zipfile.ZipFile(io.BytesIO(z.content)).namelist() == ["rundere-saved-places/SKILL.md"]
        assert client.get("/api/v1/skills/nope.zip", headers=h).status_code == 404


    # ------------------------------------------------------------------ likes & dislikes, safety (4.5)
    def test_profile_notes_and_not_my_thing(client, w):
        from app.models import DiscoveryProfile
        from discover import items as disc_items
        tok = _tok(w["alice"])
        ok(client, tok, "save_city_guide", trip_id=w["shared"], topic="food",
           place_key="ET:Aksum", summary_md="x",
           items=[{"kind": "bar", "name": "Sky Bar", "details": "Rooftop"},
                  {"kind": "cafe", "name": "Café Hafa"},
                  {"kind": "cafe", "name": "Gone Café"}])
        with SessionLocal() as s:
            alice = s.get(User, w["alice"])
            s.query(DiscoveryProfile).filter_by(traveler_id=alice.traveler_id).delete()
            s.add(DiscoveryProfile(traveler_id=alice.traveler_id,
                                   values={"notes": "Hate rooftop bars. Loved Bar Mut."}))
            rows = {i.name: i for i in s.query(DiscoveryItem).filter_by(
                trip_id=w["shared"], user_id=w["alice"], place_key="ET:Aksum")}
            disc_items.hide(rows["Sky Bar"])                  # default: not my thing
            disc_items.hide(rows["Gone Café"], "closed")      # says nothing about taste
            s.commit()
            tid = alice.traveler_id
        try:
            p = ok(client, tok, "get_discovery_profile")
            assert p["notes"] == "Hate rooftop bars. Loved Bar Mut." and p["blank"] is False
            names = [d["name"] for d in p["not_my_thing"]]
            assert "Sky Bar" in names and "Gone Café" not in names and "Café Hafa" not in names
            sky = next(d for d in p["not_my_thing"] if d["name"] == "Sky Bar")
            assert sky["city"] == "Aksum" and sky["kind"] == "bar"
            assert "not_my_thing" in p["how_to_use"] and "ask the person" in p["how_to_use"]
            snap = ok(client, tok, "get_trip", trip_id=w["shared"])
            assert snap["discovery_profile"]["notes"].startswith("Hate rooftop")
            by = {i["name"]: i for i in snap["discovery_items"]}
            assert by["Sky Bar"]["hidden_reason"] == "not_my_thing"
            assert by["Café Hafa"]["hidden_reason"] is None
            # bob never sees alice's dislikes
            bob = ok(client, _tok(w["bob"]), "get_discovery_profile")
            assert bob["not_my_thing"] == [] and bob["notes"] == ""
        finally:
            with SessionLocal() as s:
                s.query(DiscoveryProfile).filter_by(traveler_id=tid).delete()
                s.commit()

    def test_save_safety_structured(client, w):
        tok = _tok(w["alice"])
        f = ok(client, tok, "save_safety", trip_id=w["shared"], place_key="ET:Gondar",
               safety={"summary": "Generally calm.",
                       "advisories": [{"text": "Use licensed guides in the medina",
                                       "source_url": "https://gov.example/ma"},
                                      {"text": "No source", "source_url": "ftp://x"}],
                       "scams": ["Fake guides", "  "]},
               transport={"summary": "Walk the medina; petit taxis outside.",
                          "from_airport": "Grand taxi, fixed fare", "apps": ["Careem"]})
        assert f["external"] and f["status"] == "draft"
        d = f["data"]
        assert d["safety"]["advisories"] == [{"text": "Use licensed guides in the medina",
                                              "source_url": "https://gov.example/ma"}]
        assert d["safety"]["scams"] == ["Fake guides"]
        assert d["safety"]["corroborated"] is False          # one site → verify banner
        assert d["transport"]["apps"] == ["Careem"]
        assert "### Getting around" in f["body_md"] and "Verify at official source" in f["body_md"]
        assert any(s["url"] == "https://gov.example/ma" for s in f["sources"])
        # renders as headed subsections on the Discover tab
        from app.trips.routes import _safety_parts
        parts = _safety_parts(d)
        assert [p["h"] for p in parts["safety"]] == ["Summary", "Advisories", "Scams to know"]
        assert [p["h"] for p in parts["transport"]][:2] == ["Getting around", "From the airport"]
        good, err = call(client, tok, "save_safety", trip_id=w["shared"], place_key="ET:Gondar",
                         transport={"summary": ""})
        assert not good and "safety_transport needs" in err
        r = client.post(f"/api/v1/trips/{w['shared']}/findings",
                        headers={"authorization": f"Bearer {tok}"},
                        json={"topic": "food", "title": "x", "place_key": "ET:Gondar",
                              "safety_transport": {"safety": {"summary": "x"}}})
        assert r.status_code == 400 and "topic safety" in r.text
