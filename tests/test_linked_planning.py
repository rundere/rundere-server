"""SPEC-14 §6.2 and §7, D-297: a traveller's own Discover and packing on a trip on another
server. Every service this server can ask is one small server here that writes down what it is
sent; none of the host's words may be in it. All data is invented."""
import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from test_linked_edits import _text, host      # noqa: F401 - fixtures
from test_linked_trip_rules import OWN_ROWS, _tools
from test_planning_runner import ANSWERS
from test_linked_trips import _item, _join, _link, _refresh, client, me      # noqa: F401

from app import linked_places, linked_trips, models as m, oauth
from app.config import settings
from app.db import SessionLocal, engine
from app.main import app
from app.trips import discovery_jobs

WORD = "Zebrafish"                       # in everything the host wrote
DATES = ("2031", "05-0")


class Services:
    """Photon, SearXNG, Open-Meteo, Frankfurter, the model and the router in one."""

    def __init__(self):
        self.asked, services = [], self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def go(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
                path = urllib.parse.unquote_plus(self.path)
                services.asked.append((path, body))
                data = json.dumps(services.say(path)).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            do_GET = do_POST = go
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def say(self, path):
        if path.startswith("/photon"):
            if "nowhere" in path:
                return {"features": []}
            return {"features": [{"geometry": {"coordinates": [-8.42, 40.21]}, "properties": {
                "name": "Coimbra", "city": "Coimbra", "countrycode": "PT", "type": "city"}}]}
        if path.startswith("/search"):
            return {"results": [{"url": "https://guide.example.test/a", "title": "Guide",
                                 "content": "Example Tavern serves soup"}]}
        if path.startswith("/weather"):
            days = [f"2030-05-0{d}" for d in range(1, 10)]
            return {"daily": {"time": days, "temperature_2m_max": [30] * 9,
                              "temperature_2m_min": [20] * 9, "precipitation_sum": [0] * 9}}
        return {"message": {"content": "{}"}, "rates": {}}

    def to(self, *starts):
        return [f"{p} {b}" for p, b in self.asked if p.startswith(starts)]


@pytest.fixture
def services(monkeypatch):
    s = Services()
    for name, value in (("photon_url", f"{s.url}/photon"), ("searxng_url", s.url),
                        ("open_meteo_url", f"{s.url}/weather"), ("valhalla_url", f"{s.url}/route"),
                        ("open_meteo_archive_url", f"{s.url}/weather"),
                        ("frankfurter_url", f"{s.url}/rates"), ("ai_enabled", True),
                        ("ai_provider", "ollama"), ("ai_url", f"{s.url}/ai"),
                        ("ai_model_chat", "test")):
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr("discover.search._EMPTY_RETRY_BACKOFF", ())
    monkeypatch.setattr(discovery_jobs, "_EXECUTOR",
                        SimpleNamespace(submit=lambda fn, *a, **k: fn(*a, **k)))
    yield s
    s.server.shutdown()


@pytest.fixture
def trip(me, host):      # noqa: F811
    """Joined, with the host's word in every field, two real places among them."""
    d = host.doc
    d["trip"] |= {"name": f"{WORD} ski beach temple", "notes": f"{WORD} hiking business"}
    d["people"][0]["name"] = f"{WORD} Ana"
    pin = {"role": "place", "label": WORD, "lat": 11.111, "lon": 22.222, "source": "link",
           "address": WORD}
    d["timeline"] = [
        {**_item("one", f"{WORD} mountain temple"), "geo": {
            "points": [pin], "complete": True, "route": None}},
        {**_item("two"), "type": "flight", "values": {
            "from": "LIS", "to": f"OPO {WORD}", "when": "2031-05-01T08:00", "airline": WORD}},
        {**_item("three"), "type": "lodging", "values": {
            "name": f"{WORD} Resort", "type": "resort", "notes": WORD,
            "address": f"1 {WORD} Street", "when": "2031-05-01",
            "mapLink": f"https://maps.example.test/{WORD}"}},
        {**_item("five"), "type": "tour", "values": {
            "name": f"{WORD} walk", "location": "Funchal", "when": "2031-05-03T10:00"}},
        {**_item("four"), "type": "train", "values": {
            "from": "Faro", "to": "faro", "when": "2031-05-06T10:00"}}]
    host.stamp()
    trip_id = _join(me, host)
    with SessionLocal() as s:                              # their packing questionnaire
        from planning.runner import answer_questionnaire
        answer_questionnaire(s, user_id=me.id, traveler_id=me.traveler,
                             answers=ANSWERS)
        s.commit()
    yield trip_id
    with SessionLocal() as s:
        for model in (m.InventoryItem, m.Bag, m.PackingTemplate):
            s.query(model).filter_by(user_id=me.id).delete()
        s.query(m.PackingProfile).filter_by(traveler_id=me.traveler).delete()
        s.commit()


def _choose(me, trip_id, status=200, **data):      # noqa: F811
    r = me.post(f"/trips/{trip_id}/derived-locations/mine", **data)
    assert r.status_code == status, r.text
    return _text(r)


def _places(me, trip_id):      # noqa: F811
    r = me.get(f"/api/v1/trips/{trip_id}/discover/places")
    assert r.status_code == 200, r.text
    return {p["key"] for p in r.json()["places"]}


def _own(trip_id):
    with SessionLocal() as s:
        return {t: n for t in OWN_ROWS - {"travel_items"} if (n := s.execute(
            m.Base.metadata.tables[t].select().where(
                m.Base.metadata.tables[t].c.trip_id == trip_id)).fetchall())}


def test_only_the_tables_own_entries_are_suggested(me, trip):      # noqa: F811
    sheet = _text(me.get(f"/trips/{trip}/derived-locations"))
    offered = sheet[sheet.index("Or tap one"):sheet.index("Dates for food")]
    # "OPO Zebrafish" and "faro" are not entries, and "LIS" is shown as the city it is.
    assert "Lisbon, PT" in offered and "Funchal, PT" in offered and "Faro, PT" in offered
    assert WORD not in offered and "Porto" not in offered and "LIS<" not in offered
    page = _choose(me, trip, suggestion="PT:Lisbon")
    assert _places(me, trip) == {"PT:Lisbon"} and 'hx-swap-oob="true"' in page
    kept = _link(trip).places["places"][0]
    assert kept["city"] == "Lisbon" and abs(kept["lat"] - 38.7) < 0.2
    for key in ("PT:Nowhere", "XX:Lisbon", f"PT:{WORD}", ":", "PT"):
        assert "wasn't found" in _choose(me, trip, suggestion=key), key
    _choose(me, trip, what="remove", remove="PT:Lisbon")
    assert _places(me, trip) == set()


def test_none_of_the_hosts_words_reach_any_service(me, trip, services):      # noqa: F811
    api = f"/api/v1/trips/{trip}"
    # Nothing chosen: nothing to ask anybody about.
    me.post(f"/trips/{trip}/discover")
    me.post(f"/trips/{trip}/pack")
    assert services.asked == [] and "discovery_findings" not in _own(trip)

    _choose(me, trip, place="Coimbra, Portugal")
    assert services.to("/photon") == ["/photon/api?q=Coimbra, Portugal&limit=1 "]
    _choose(me, trip, suggestion="PT:Lisbon")
    assert len(services.asked) == 1                        # the table's entry needs nobody
    assert _places(me, trip) == {"PT:Coimbra", "PT:Lisbon"}

    def everything():
        me.post(f"/trips/{trip}/discover")
        for body in ({}, {"topic": "food"}, {"topic": "weather", "place_key": "PT:Lisbon"}):
            assert me.ask("post", f"{api}/discover", json=body).status_code == 202
        with SessionLocal() as s:
            found = s.query(m.DiscoveryFinding).filter_by(trip_id=trip, user_id=me.id).all()
        assert {f.topic for f in found} >= {"weather", "plugs", "currency"}
        for f in found:
            me.post(f"/trips/{trip}/finding/{f.id}/rerun")
            me.ask("post", f"{api}/findings/{f.id}/rerun")
        assert me.post(f"/trips/{trip}/pack").status_code == 200
        assert me.ask("post", f"{api}/packing/generate").status_code == 200
        for path in ("", "/derived-locations", "/discover/status", "/map", "/timeline.pdf"):
            assert me.get(f"/trips/{trip}{path}").status_code in (200, 404), path
        me.get(api)
    everything()
    assert services.to("/search") and services.to("/ai") and services.to("/weather")
    sent = json.dumps(services.asked)
    for theirs in (WORD, "11.111", "22.222", "Funchal", "Faro", "faro", "temple", "OPO"):
        assert theirs not in sent, theirs
    # A model and a web search aren't told the host's dates either, until they are the person's.
    assert not [x for x in services.to("/search", "/ai") if "2031" in x or "May" in x]
    services.asked.clear()
    assert "before the first" in _choose(me, trip, what="dates", start="2031-05-04",
                                         end="2031-05-03")
    _choose(me, trip, what="dates", start="2031-05-02", end="2031-05-03")
    everything()
    assert [x for x in services.to("/search", "/ai") if "2031" in x]
    assert WORD not in json.dumps(services.asked)

    # A list goes by the kinds of items and by what the person chose, not by words.
    with SessionLocal() as s:
        plan = s.query(m.PackingPlan).filter_by(trip_id=trip, status="done").order_by(
            m.PackingPlan.generated_at.desc()).first()
    assert plan.context["transport"] == ["flight", "train"]
    assert not {"temple", "hiking", "beach", "ski", "business"} & set(plan.context["activity_tags"])
    assert plan.context["accommodation"] == [] and plan.context["countries"] == ["PT"]
    assert WORD not in json.dumps([plan.context, plan.tasks, plan.warnings, plan.archetypes])


def test_the_page_and_an_assistant(me, trip, services):      # noqa: F811
    page = _text(me.get(f"/trips/{trip}"))
    assert 'data-tab="discovery"' in page and 'data-tab="packing"' in page
    assert "Choose places" in page and "Run discovery</button>" not in page
    assert "with your own Discover research and packing list" in page       # before leaving
    _choose(me, trip, suggestion="PT:Lisbon")
    assert "Run discovery</button>" in _text(me.get(f"/trips/{trip}"))

    with TestClient(app) as running:
        rpc = _tools(running, SimpleNamespace(id=me.id))

        def call(tool, **args):
            out = rpc("tools/call", {"name": tool, "arguments": {"trip_id": trip, **args}})
            assert not out.get("isError"), out
            return json.loads(out["content"][0]["text"])
        call("save_city_guide", topic="food", place_key="PT:Lisbon", summary_md="Soup",
             items=[{"name": "Example Tavern", "kind": "restaurant", "what_to_get": "Soup"}])
        call("add_packing_item", label="Boots", category="footwear")
        seen = call("get_trip")
        assert seen["packing"]["items"] and seen["discovery_items"][0]["name"] == "Example Tavern"
        assert "PT:Lisbon" in {p["key"] for p in seen["places"]}
        assert seen["trip"]["can_plan"] and not seen["trip"]["can_edit"]
        # Discover stays here: a row of it can't go onto the host's timeline.
        item = seen["discovery_items"][0]["id"]
        assert rpc("tools/call", {"name": "add_item_to_timeline", "arguments": {
            "trip_id": trip, "item_id": item}}).get("isError")
    assert me.get(f"/trips/{trip}/discovery-item/{item}/to-timeline").status_code == 404
    assert "Add to timeline" not in _text(me.get(f"/trips/{trip}"))
    # Where they are going is the person's to say: an assistant has read the host's words.
    with SessionLocal() as s:
        token = oauth.create_pat(s, s.get(m.User, me.id), "t")[1]
    r = client.post(f"/trips/{trip}/derived-locations/mine",
                    headers={"authorization": f"Bearer {token}"}, data={"place": WORD})
    assert r.status_code in (303, 401, 403) and not services.to("/photon")


def test_nobody_else_and_not_as_a_viewer(me, trip, host, services):      # noqa: F811
    _choose(me, trip, suggestion="PT:Lisbon")
    me.ask("post", f"/api/v1/trips/{trip}/packing-items", json={"label": "Boots"})
    me.post(f"/trips/{trip}/discover")
    before = _own(trip)
    assert before
    assert me.post(f"/trips/{trip}/derived-locations/mine", me.sam, place="X").status_code == 404
    assert me.ask("get", f"/api/v1/trips/{trip}", me.sam).status_code == 404
    host.doc["role"] = "viewer"
    host.etag += 1
    _refresh(trip)
    page = _text(me.get(f"/trips/{trip}"))
    assert 'data-tab="packing"' not in page and 'data-tab="discovery"' not in page
    assert me.get(f"/trips/{trip}/derived-locations").status_code == 404
    for path in ("discover", "pack", "derived-locations/mine"):
        assert me.post(f"/trips/{trip}/{path}").status_code == 403, path
    # Nor what they made before, by its own address.
    with SessionLocal() as s:
        finding = s.query(m.DiscoveryFinding.id).filter_by(trip_id=trip).first()[0]
        line = s.query(m.PackingItem.id).filter_by(trip_id=trip).first()[0]
    for path in ("discover/status", f"finding/{finding}/edit"):
        assert me.get(f"/trips/{trip}/{path}").status_code == 404, path
    assert me.get(f"/api/v1/trips/{trip}/discover/status").status_code == 404
    assert me.post(f"/trips/{trip}/pack-item/{line}/pack").status_code == 403
    snapshot = me.get(f"/api/v1/trips/{trip}").json()
    assert not snapshot["discovery"] and not snapshot["packing"]
    assert _own(trip) == before                            # kept, and back with the role
    host.doc["role"] = "traveller"
    host.etag += 1
    _refresh(trip)
    assert me.get(f"/api/v1/trips/{trip}").json()["packing"]["items"]


@pytest.mark.parametrize("how", ["leave", "ended"])
def test_it_goes_with_the_copy(me, trip, host, services, how):      # noqa: F811
    _choose(me, trip, suggestion="PT:Lisbon")
    me.ask("post", f"/api/v1/trips/{trip}/packing-items", json={"label": "Boots"})
    me.post(f"/trips/{trip}/discover")
    link_id = _link(trip).id
    if how == "leave":
        me.post(f"/trips/{trip}/leave")
    else:
        host.answers["GET", "/link/v1/trip"] = 410
        assert _refresh(trip) == "ended"
        with SessionLocal() as s:
            assert s.get(m.LinkedTrip, link_id).places is None
        assert "with your own Discover research and packing list" in _text(me.get("/trips"))
    assert _own(trip) == {}
    assert not [x for x in host.asked if x[0] == "POST" and "edits" in x[1]]


def test_what_is_typed(me, trip, services, monkeypatch):      # noqa: F811
    assert "wasn't found" in _choose(me, trip, place="nowhere at all")
    assert "wasn't found" in _choose(me, trip, place="   ")
    _choose(me, trip, place="LIS")                         # a code needs nobody
    assert _places(me, trip) == {"PT:Lisbon"}
    _choose(me, trip, place="Coimbra\n" + "x" * 5000)
    assert max(len(p) for p, _ in services.asked) < 300
    monkeypatch.setattr(settings, "photon_url", "http://127.0.0.1:9")
    _choose(me, trip, place="Funchal")                     # no geocoder: one city of that name
    assert _places(me, trip) == {"PT:Lisbon", "PT:Coimbra", "PT:Funchal"}
    monkeypatch.setattr(linked_places, "MAX_PLACES", 3)
    assert "can have 3" in _choose(me, trip, suggestion="PT:Faro")
    for start, end in (("2031-05-01", ""), ("x", "y"), ("2031-02-31", "2031-03-01")):
        assert "Give both dates" in _choose(me, trip, what="dates", start=start, end=end)


def test_a_new_invitation_after_a_refused_link_keeps_them(me, trip, host, services):  # noqa: F811
    _choose(me, trip, suggestion="PT:Lisbon")
    with SessionLocal() as s:
        s.query(m.LinkedTrip).filter_by(trip_id=trip).update({"state": linked_trips.REFUSED})
        s.commit()
    from test_linked_trips import CODE
    host.credentials.clear()
    assert _join(me, host, "Z" + CODE[1:]) == trip
    assert _places(me, trip) == {"PT:Lisbon"}


@pytest.mark.parametrize("when", ["profile_ready", "assemble"])
def test_leaving_while_a_list_is_made_leaves_nothing(me, trip, host, monkeypatch, when):  # noqa: F811
    """Before the first row is written, and (the rest rolls back) from inside the run."""
    from planning import runner
    if when == "assemble" and engine.dialect.name == "sqlite":
        pytest.skip("SQLite has one writer, so nobody leaves while rows are being written")
    _choose(me, trip, suggestion="PT:Lisbon")
    real, left = getattr(runner, when), []

    def meanwhile(*a, **k):
        if not left:
            t = threading.Thread(target=lambda: left.append(
                me.post(f"/trips/{trip}/leave").status_code))
            t.start()
            t.join(20)
        return real(*a, **k)
    monkeypatch.setattr(runner, when, meanwhile)
    assert me.post(f"/trips/{trip}/pack").status_code == 404
    assert left == [303] and _own(trip) == {} and _link(trip) is None
