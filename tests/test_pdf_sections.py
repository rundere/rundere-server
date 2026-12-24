"""The trip PDF's sections and addresses (SPEC-8 §13, D-233, YONDER-311).

Everything here is fictional: example names, example.test hosts, invented
codes. Maps are switched off or schematic, so nothing touches the network.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pytest

try:
    import sqlalchemy  # noqa: F401
    DEPS = True
except ImportError:
    DEPS = False

pytestmark = pytest.mark.skipif(not DEPS, reason="needs the app's dependencies")

if DEPS:
    from app.db import SessionLocal, engine
    from app.models import (Base, DiscoveryFinding, PackingItem, Trip, TripActivity,
                            TravelerIdentity, TripTraveler, User)
    from app.trips import geo
    from app.trips import pdf
    from app.trips.pdf import Sections, render_timeline_html, sections_from_query, timeline_context
    Base.metadata.create_all(engine)

YYZ, PHX = (43.6777, -79.6248), (33.4342, -112.0116)


def _airport_pt(role, code, lat, lon, address):
    return {"role": role, "label": code, "lat": lat, "lon": lon, "source": "airport",
            "address": address}


@pytest.fixture
def trip(monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "map_tile_url", "")
    with SessionLocal() as s:
        ta = TravelerIdentity(display_name="Example Ada PDF", kind="guest")
        tb = TravelerIdentity(display_name="Example Ben PDF", kind="guest")
        s.add_all([ta, tb]); s.flush()
        a = User(username="pdf-sections-ada", auth_source="local", traveler_id=ta.id)
        b = User(username="pdf-sections-ben", auth_source="local", traveler_id=tb.id)
        s.add_all([a, b]); s.flush()
        t = Trip(name="PDF sections test", start_date="2031-05-01", end_date="2031-05-04",
                 owner_id=a.id)
        s.add(t); s.flush()
        s.add_all([TripTraveler(trip_id=t.id, traveler_id=ta.id, role="owner"),
                   TripTraveler(trip_id=t.id, traveler_id=tb.id, role="companion")])
        s.add_all([
            TripActivity(trip_id=t.id, type="flight", starts_at="2031-05-01T08:15",
                         values={"when": "2031-05-01T08:15", "from": "YYZ", "to": "PHX",
                                 "confirmation": "EXMPL1"},
                         geo={"points": [
                             _airport_pt("from", "YYZ", *YYZ, "Example Intl Airport, Toronto, CA"),
                             _airport_pt("to", "PHX", *PHX, "Example Sky Airport, Phoenix, US")]}),
            TripActivity(trip_id=t.id, type="lodging", starts_at="2031-05-01T15:00",
                         values={"when": "2031-05-01T15:00", "name": "Hotel Example",
                                 "address": "12 Example Way, Phoenix",
                                 "notes": "Door code 4242"},
                         geo={"points": [{"role": "place", "label": "12 Example Way, Phoenix",
                                          "lat": 33.47, "lon": -112.05, "source": "photon",
                                          "address": "Example Way 12, Phoenix, US"}]}),
            TripActivity(trip_id=t.id, type="dining", starts_at="2031-05-02T19:30",
                         values={"when": "2031-05-02T19:30", "name": "Example Bistro"},
                         geo={"points": [{"role": "place", "label": "Example Bistro",
                                          "lat": 33.45, "lon": -112.07, "source": "photon",
                                          "address": "Sample Street 7, Phoenix, US"}]}),
            TripActivity(trip_id=t.id, type="taxi", starts_at="2031-05-03T09:00",
                         values={"when": "2031-05-03T09:00", "company": "Example Cabs",
                                 "from": "12 Example Way", "to": "40 Sample Road"}),
        ])
        s.commit()
        ids = {"trip": t.id, "a": a.id, "b": b.id}
    yield ids
    with SessionLocal() as s:
        s.query(TripActivity).filter(TripActivity.trip_id == ids["trip"]).delete()
        s.query(PackingItem).filter(PackingItem.trip_id == ids["trip"]).delete()
        s.query(DiscoveryFinding).filter(DiscoveryFinding.trip_id == ids["trip"]).delete()
        s.query(TripTraveler).filter(TripTraveler.trip_id == ids["trip"]).delete()
        for u in s.query(User).filter(User.id.in_([ids["a"], ids["b"]])).all():
            tid = u.traveler_id
            s.delete(u)
            s.flush()
            if tid:
                s.delete(s.get(TravelerIdentity, tid))
        s.delete(s.get(Trip, ids["trip"]))
        s.commit()


def _html(ids, sections=None, who="a"):
    with SessionLocal() as s:
        user = s.get(User, ids[who]) if who else None
        return render_timeline_html(s, s.get(Trip, ids["trip"]), sections, user)


def _ctx(ids, sections=None):
    with SessionLocal() as s:
        return timeline_context(s, s.get(Trip, ids["trip"]), sections)


def _acts(ctx):
    return {a["type"]: a for d in ctx["days"] for a in d["activities"]}


# ------------------------------------------------------------------ the flags

def test_a_link_without_flags_keeps_the_old_pdf():
    assert sections_from_query({}) == Sections()
    assert sections_from_query({"times": "false"}) == Sections(times=False)


def test_the_form_sends_only_ticked_boxes():
    from starlette.datastructures import QueryParams
    got = sections_from_query(QueryParams("pick=1&maps=1&packing=1"))
    assert got == Sections(times=False, addresses=False, maps=True, details=False,
                           packing=True, discover=False, topics=frozenset())


def test_discover_topics_come_as_ticked_boxes():
    from starlette.datastructures import QueryParams
    got = sections_from_query(QueryParams("pick=1&discover=1&topic=plugs&topic=food&topic=nope"))
    assert got.discover and got.topics == frozenset({"plugs", "food"})
    # A link that names no topic gets them all.
    assert sections_from_query(QueryParams("discover=1")).topics is None


# ------------------------------------------------------------------ what each one leaves out

def test_by_default_times_addresses_and_details_print(trip):
    html = _html(trip)
    assert "8:15" in html and "EXMPL1" in html and "Door code 4242" in html
    assert "12 Example Way, Phoenix" in html
    # the found address where nothing was typed, labelled as found
    assert "Address (from the map)" in html and "Sample Street 7, Phoenix, US" in html
    # the typed lodging address wins over Photon's version of it
    assert "Example Way 12, Phoenix, US" not in html
    # airports, from the bundled table, not marked as found
    assert "From address" in html and "Example Intl Airport, Toronto, CA" in html
    assert "From address (from the map)" not in html


def test_no_times_keeps_the_days_but_not_when(trip):
    ctx = _ctx(trip, Sections(times=False))
    acts = _acts(ctx)
    assert all(a["time_label"] == "" for a in acts.values())
    assert not any(r["label"] in ("Departure", "Check-in", "Check-out", "Reservation")
                   for a in acts.values() for r in a["rows"])
    html = _html(trip, Sections(times=False))
    assert "8:15" not in html and "7:30" not in html
    assert "Hotel Example" in html and "Example Bistro" in html


def test_no_addresses_leaves_out_typed_found_and_airport_addresses(trip):
    html = _html(trip, Sections(addresses=False))
    for text in ("12 Example Way", "40 Sample Road", "Sample Street 7",
                 "Example Intl Airport", "Address (from the map)"):
        assert text not in html, text
    # the itinerary stays: the flight's airports by code, the places by name
    assert "YYZ" in html and "Hotel Example" in html and "Example Cabs" in html


def test_no_details_leaves_out_codes_and_notes(trip):
    html = _html(trip, Sections(details=False))
    assert "EXMPL1" not in html and "Door code 4242" not in html
    assert "Hotel Example" in html and "8:15" in html


def test_no_maps_draws_none_and_numbers_nothing(trip):
    ctx = _ctx(trip, Sections(maps=False))
    assert ctx["trip_map"] is None and ctx["flight_map"] is None
    assert not any(a.get("map_no") for a in _acts(ctx).values())
    with_maps = _ctx(trip)
    assert with_maps["trip_map"] and with_maps["flight_map"]


# ------------------------------------------------------------------ personal sections

def _pack(ids, who, label, status="draft"):
    with SessionLocal() as s:
        s.add(PackingItem(trip_id=ids["trip"], user_id=ids[who], item_key=f"x:{label}",
                          label=label, category="clothing", quantity=2, bag="carry_on",
                          status=status))
        s.commit()


def test_packing_is_the_downloaders_own_list(trip):
    _pack(trip, "a", "Example rain shell")
    _pack(trip, "a", "Example spare socks", status="packed")
    _pack(trip, "a", "Example suggested hat", status="suggested")
    _pack(trip, "b", "Ben's example scarf")
    assert "My packing list" not in _html(trip)                     # off by default
    html = _html(trip, Sections(packing=True))
    assert "My packing list" in html
    assert "2 × Example rain shell" in html and "Example spare socks" in html
    assert "Example suggested hat" not in html
    assert "Ben&#39;s example scarf" not in html and "Ben's example scarf" not in html
    ben = _html(trip, Sections(packing=True), who="b")
    assert "example scarf" in ben and "Example rain shell" not in ben


def test_briefing_is_the_downloaders_own_research(trip):
    with SessionLocal() as s:
        s.add_all([
            DiscoveryFinding(trip_id=trip["trip"], user_id=trip["a"], topic="plugs",
                             scope="country", place_key="US", status="draft",
                             body_md="Example plugs: type A and B, 120 V."),
            DiscoveryFinding(trip_id=trip["trip"], user_id=trip["a"], topic="visa",
                             scope="country", place_key="US", status="rejected",
                             body_md="Example rejected visa note."),
            DiscoveryFinding(trip_id=trip["trip"], user_id=trip["a"], topic="food",
                             scope="city", place_key="US:Phoenix", status="draft",
                             body_md="Example food write-up."),
            DiscoveryFinding(trip_id=trip["trip"], user_id=trip["b"], topic="safety",
                             scope="country", place_key="US", status="draft",
                             body_md="Ben's example safety note."),
        ])
        s.commit()
    html = _html(trip, Sections(discover=True))
    assert "<h2>Discover</h2>" in html and "Example plugs: type A and B" in html
    assert "Example food write-up" in html               # every topic, unless unticked
    assert "Example rejected visa note" not in html
    assert "safety note" not in html
    only = _html(trip, Sections(discover=True, topics=frozenset({"plugs"})))
    assert "Example plugs" in only and "Example food write-up" not in only
    assert "<h2>Discover</h2>" not in _html(trip, Sections(discover=True,
                                                          topics=frozenset()))
    # The form offers a box per topic Ada has something in; not Ben's, not rejected.
    with SessionLocal() as s:
        offered = [t["key"] for t in pdf.briefing_topics(s, trip["trip"], s.get(User, trip["a"]))]
    assert offered == ["plugs", "food"]


def test_briefing_places_read_as_words():
    assert pdf._place("FR:Nice") == "Nice, FR" and pdf._place("FR") == "FR"


def test_a_viewer_gets_neither_packing_nor_briefing(trip, monkeypatch):
    _pack(trip, "a", "Example rain shell")
    from app import scope
    monkeypatch.setattr(scope, "can_edit_trip", lambda *a, **k: False)
    html = _html(trip, Sections(packing=True, discover=True))
    assert "My packing list" not in html and "Example rain shell" not in html


# ------------------------------------------------------------------ addresses on pins

class _Geocoder:
    def geocode_place(self, place):
        from resolve.geocode import GeocodeResult
        return GeocodeResult(lat=33.45, lon=-112.07, country="US", city="Phoenix",
                             name=place.get("raw"), confidence="verified",
                             address="Sample Street 7")

    def geocode_freeform(self, text):
        return None


class _Airport:
    lat, lon = YYZ
    name, municipality, country = "Example Intl Airport", "Toronto", "CA"


def test_locating_keeps_the_address_it_was_given():
    loc = geo.Locator(geocoder=_Geocoder(), airport=lambda code: _Airport(), route_url="")
    g = geo.locate_activity("dining", {"name": "Example Bistro"}, locator=loc)
    assert g["points"][0]["address"] == "Sample Street 7, Phoenix, US"
    f = geo.locate_activity("flight", {"from": "YYZ", "to": "YYZ"}, locator=loc)
    assert f["points"][0]["address"] == "Example Intl Airport, Toronto, CA"


def test_a_pin_from_before_addresses_is_located_again_once():
    values = {"name": "Example Bistro"}
    key = geo.fingerprint("dining", values)
    old = {"points": [{"role": "place", "label": "Example Bistro", "lat": 1.0, "lon": 2.0,
                       "source": "photon"}], "key": key, "complete": True}
    assert not geo._reusable(old, key)
    old["points"][0]["address"] = None                   # looked up, none found
    assert geo._reusable(old, key)
    link = {"points": [{"role": "place", "label": "Example Bistro", "lat": 1.0, "lon": 2.0,
                        "source": "link"}], "key": key, "complete": True}
    assert geo._reusable(link, key)                      # a link pin never had one


def test_the_api_lists_the_flags():
    from app.main import app
    op = app.openapi()["paths"]["/api/v1/trips/{trip_id}/timeline.pdf"]["get"]
    names = {p["name"] for p in op["parameters"]}
    assert {"times", "addresses", "maps", "details", "packing", "discover", "topic"} <= names
    assert pdf.Sections().packing is False


# ------------------------------------------------------------------ the upgrade step

def test_upgrade_locates_old_pins_once(monkeypatch):
    from app import upgrade
    from app.models import ServerSetting
    calls = []
    monkeypatch.setattr(upgrade, "STEPS", (("test-step", lambda s: calls.append(1) or "ok"),))
    with SessionLocal() as s:
        s.query(ServerSetting).filter(ServerSetting.key == "upgrade:test-step").delete()
        s.commit()
        assert upgrade.pending(s) == ["test-step"]
    assert upgrade.run(SessionLocal) == {"test-step": "ok"}
    assert upgrade.run(SessionLocal) == {} and calls == [1]       # done means done
    with SessionLocal() as s:
        assert upgrade.pending(s) == []


def test_a_failed_upgrade_step_runs_again(monkeypatch):
    from app import upgrade
    from app.models import ServerSetting

    def boom(session):
        raise RuntimeError("example failure")
    monkeypatch.setattr(upgrade, "STEPS", (("test-boom", boom),))
    with SessionLocal() as s:
        s.query(ServerSetting).filter(ServerSetting.key == "upgrade:test-boom").delete()
        s.commit()
    assert upgrade.run(SessionLocal) == {"test-boom": "failed (RuntimeError)"}
    with SessionLocal() as s:
        assert upgrade.pending(s) == ["test-boom"]


def test_the_address_step_is_the_locate_backfill(monkeypatch):
    from app import upgrade
    from app.config import settings
    from app.trips import geo as geo_mod
    monkeypatch.setattr(settings, "photon_url", "http://photon.example.test:2322")
    monkeypatch.setattr(geo_mod, "backfill", lambda session: {"located": 2, "skipped": 5})
    monkeypatch.setattr(geo_mod, "geocoder_state", lambda: "ok")
    monkeypatch.setattr(geo_mod, "needs_locating", lambda session: 7)
    assert dict(upgrade.STEPS)["locate-addresses"](None) == "located=2, skipped=5"


# ---- the address step waits for a geocoder (D-233, D-146)

_STEP = "upgrade:locate-addresses"


def _fresh_address_step(with_lodging: bool):
    """Empty the timeline and the step's record; optionally one unlocated lodging."""
    from app.models import ServerSetting
    with SessionLocal() as s:
        s.query(TripActivity).delete()
        s.query(ServerSetting).filter(ServerSetting.key == _STEP).delete()
        if with_lodging:
            t = Trip(name="Upgrade locate test", start_date="2027-03-01", end_date="2027-03-03")
            s.add(t)
            s.flush()
            s.add(TripActivity(trip_id=t.id, type="lodging", starts_at="2027-03-01",
                               values={"name": "Hotel Imaginary",
                                       "address": "1 Example Street, Nowhere"}))
        s.commit()


def _step_state():
    from app import upgrade
    with SessionLocal() as s:
        return upgrade.pending(s)


def _only_address_step(monkeypatch):
    from app import upgrade
    monkeypatch.setattr(upgrade, "STEPS", tuple(x for x in upgrade.STEPS
                                                if x[0] == "locate-addresses"))
    return upgrade


def test_address_step_stays_pending_without_photon(monkeypatch, caplog):
    from app.config import settings
    upgrade = _only_address_step(monkeypatch)
    monkeypatch.setattr(settings, "photon_url", "")
    from app.trips import geo as geo_mod
    scanned = []
    # D-146: unconfigured means no scan and no backfill at all.
    monkeypatch.setattr(geo_mod, "needs_locating", lambda s: scanned.append("scan") or 1)
    monkeypatch.setattr(geo_mod, "backfill", lambda *a, **k: scanned.append("backfill") or {})
    _fresh_address_step(with_lodging=True)
    try:
        with caplog.at_level("INFO", logger="rundere.upgrade"):
            out = upgrade.run(SessionLocal)
        assert scanned == []
        assert out["locate-addresses"].startswith("not yet")
        assert _step_state() == ["locate-addresses"]
        assert not [r for r in caplog.records if r.levelname in ("ERROR", "WARNING")
                    or r.exc_info]                       # quiet: no traceback per start
    finally:
        _fresh_address_step(with_lodging=False)


def test_address_step_stays_pending_when_photon_is_down(monkeypatch):
    import urllib.error
    import urllib.request
    from app.config import settings
    upgrade = _only_address_step(monkeypatch)
    monkeypatch.setattr(settings, "photon_url", "http://photon.example.test:2322")

    def refused(*a, **k):
        raise urllib.error.URLError(ConnectionRefusedError("refused"))
    monkeypatch.setattr(urllib.request, "urlopen", refused)
    _fresh_address_step(with_lodging=True)
    try:
        assert upgrade.run(SessionLocal)["locate-addresses"].startswith("not yet")
        assert _step_state() == ["locate-addresses"]
    finally:
        _fresh_address_step(with_lodging=False)


def test_address_step_done_once_photon_answers(monkeypatch):
    import io
    import json
    import urllib.request
    from app.config import settings
    upgrade = _only_address_step(monkeypatch)
    monkeypatch.setattr(settings, "photon_url", "http://photon.example.test:2322")
    body = json.dumps({"features": [{
        "geometry": {"coordinates": [10.0, 20.0]},
        "properties": {"name": "Hotel Imaginary", "street": "Example Street",
                       "housenumber": "1", "city": "Nowhere", "countrycode": "ZZ"}}]}).encode()
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: io.BytesIO(body))
    _fresh_address_step(with_lodging=True)
    try:
        out = upgrade.run(SessionLocal)
        assert out == {"locate-addresses": "located=1, partial=0, unlocated=0, skipped=0"}
        assert _step_state() == []
    finally:
        _fresh_address_step(with_lodging=False)


def test_address_step_not_recorded_with_nothing_to_locate_and_no_photon(monkeypatch):
    # D-146: unconfigured returns before the scan, so even an empty timeline
    # isn't recorded; a later TX_PHOTON_URL still triggers the step.
    from app.config import settings
    upgrade = _only_address_step(monkeypatch)
    monkeypatch.setattr(settings, "photon_url", "")
    _fresh_address_step(with_lodging=False)
    assert upgrade.run(SessionLocal)["locate-addresses"].startswith("not yet")
    assert _step_state() == ["locate-addresses"]
    _fresh_address_step(with_lodging=False)


# ---- a pin from before 5.0 is never lost to a geocoder that can't answer (D-146)

def _old_pin(values):
    """A pre-5.0 Photon pin: located and complete, but kept no address."""
    return {"points": [{"role": "place", "label": "Hotel Imaginary", "lat": 20.0, "lon": 10.0,
                        "source": "photon"}],
            "key": geo.fingerprint("lodging", values), "complete": True, "at": "2026-10-01"}


def _lodging_with_old_pin():
    values = {"name": "Hotel Imaginary", "address": "1 Example Street, Nowhere"}
    with SessionLocal() as s:
        s.query(TripActivity).delete()
        t = Trip(name="Old pin test", start_date="2027-03-01", end_date="2027-03-03")
        s.add(t)
        s.flush()
        a = TripActivity(trip_id=t.id, type="lodging", starts_at="2027-03-01",
                         values=values, geo=_old_pin(values))
        s.add(a)
        s.commit()
        return a.id, values


def test_backfill_keeps_an_old_pin_when_photon_is_unset(monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "photon_url", "")
    aid, values = _lodging_with_old_pin()
    try:
        with SessionLocal() as s:
            geo.backfill(s)
        with SessionLocal() as s:
            assert s.get(TripActivity, aid).geo == _old_pin(values)
    finally:
        _fresh_address_step(with_lodging=False)


def test_the_upgrade_step_leaves_old_pins_alone_until_photon_answers(monkeypatch):
    from app.config import settings
    upgrade = _only_address_step(monkeypatch)
    monkeypatch.setattr(settings, "photon_url", "")
    aid, values = _lodging_with_old_pin()
    from app.models import ServerSetting
    with SessionLocal() as s:
        s.query(ServerSetting).filter(ServerSetting.key == _STEP).delete()
        s.commit()
    called = []
    monkeypatch.setattr(geo, "backfill", lambda *a, **k: called.append(1) or {})
    try:
        assert upgrade.run(SessionLocal)["locate-addresses"].startswith("not yet")
        assert called == []                                   # nothing rescanned
        with SessionLocal() as s:
            assert s.get(TripActivity, aid).geo == _old_pin(values)
    finally:
        _fresh_address_step(with_lodging=False)


def test_saving_an_old_activity_with_photon_down_keeps_its_pin(monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "photon_url", "")
    values = {"name": "Hotel Imaginary", "address": "1 Example Street, Nowhere"}
    old = _old_pin(values)
    assert geo.locate_activity("lodging", values, old_geo=old) == old


def test_a_better_or_moved_location_still_replaces_the_pin():
    old = {"points": [{"lat": 1, "lon": 1}], "key": "k", "complete": True}
    better = {"points": [{"lat": 1, "lon": 1, "address": "x"}], "key": "k", "complete": True}
    moved = {"points": [], "key": "other", "complete": False}
    assert geo.keep_better(old, better) is better
    assert geo.keep_better(old, moved) is moved            # values changed: old pin is wrong now
    assert geo.keep_better(None, moved) is moved


def test_the_food_section_says_to_ask_everyone(trip):
    """D-289: as the trip page does, only with the food research, naming nobody."""
    line = "anyone has no allergies or other needs: ask everyone."
    with SessionLocal() as s:
        for topic in ("food", "plugs"):
            s.add(DiscoveryFinding(trip_id=trip["trip"], user_id=trip["a"], topic=topic,
                                   scope="trip", place_key="", resolver=topic, confidence="medium",
                                   body_md=f"Example {topic}", data={}, sources=[],
                                   status="draft"))
        s.commit()
    assert _html(trip, Sections(discover=True)).count(line) == 1
    assert line not in _html(trip, Sections(discover=True, topics=frozenset({"plugs"})))


def _drives(ids, n):
    """`n` drives with a road line of five points and two pins each."""
    from resolve.routing import encode_polyline
    with SessionLocal() as s:
        for k in range(n):
            line = [(33 + k + i / 10, -112.0) for i in range(5)]
            s.add(TripActivity(
                trip_id=ids["trip"], type="drive", starts_at=f"2031-05-02T1{k}:00",
                values={"when": f"2031-05-02T1{k}:00", "from": f"Stop {k}", "to": f"Stop {k + 1}"},
                geo={"points": [{"role": r, "label": r, "lat": la, "lon": lo, "source": "photon",
                                 "address": None}
                                for r, (la, lo) in (("from", line[0]), ("to", line[-1]))],
                     "route": {"polyline": encode_polyline(line)}}))
        s.commit()


def test_one_pdf_draws_only_so_many_drive_maps(trip, monkeypatch):
    """Past the cap a drive is still printed, and says why it has no map."""
    _drives(trip, 4)
    assert _html(trip).count('class="route-map"') == 4 and pdf.NO_ROUTE_MAP not in _html(trip)
    monkeypatch.setattr(pdf, "MAX_DRIVE_MAPS", 3)
    html = _html(trip)
    assert html.count('class="route-map"') == 3 and html.count(pdf.NO_ROUTE_MAP) == 1
    assert "Stop 4" in html


def test_every_map_in_a_pdf_shares_one_total(trip, monkeypatch):
    from app.trips import maps
    _drives(trip, 4)
    drawn, real = [], maps.render_map

    def count(markers, lines, **kw):
        drawn.append(sum(len(ln.points) for ln in lines))
        return real(markers, lines, **kw)
    monkeypatch.setattr(maps, "render_map", count)
    # The flight's arc (49), then per drive its line twice (5 + 5) and two pins (40).
    monkeypatch.setattr(pdf, "MAX_DRAWN", 49 + 2 * 50)
    html = _html(trip)
    assert html.count('class="route-map"') == 2 and html.count(pdf.NO_ROUTE_MAP) == 2
    assert sum(drawn) <= pdf.MAX_DRAWN


def test_a_long_note_without_spaces_is_laid_out_quickly(trip):
    """The table's columns are fixed, not worked out from the text."""
    import time
    with SessionLocal() as s:
        note = "".join(chr(0x4E00 + i * i * 7 % 20000) for i in range(6000))
        s.add(TripActivity(trip_id=trip["trip"], type="dining", starts_at="2031-05-02",
                           values={"when": "2031-05-02", "name": "Example Cafe", "address": note,
                                   "notes": note}))
        s.commit()
        began = time.monotonic()
        assert pdf.render_timeline_pdf(s, s.get(Trip, trip["trip"])).startswith(b"%PDF")
    assert time.monotonic() - began < 10


def _pdf(ids):
    with SessionLocal() as s:
        return pdf.render_timeline_pdf(s, s.get(Trip, ids["trip"]))


def _pages(data):
    import io
    from pypdf import PdfReader
    return [p.extract_text() for p in PdfReader(io.BytesIO(data)).pages]


def test_a_very_long_trip_is_laid_out_in_parts(trip, monkeypatch):
    """Everything is printed once, in order, with the pages numbered through."""
    _drives(trip, 4)
    whole = _pages(_pdf(trip))
    assert f"Page 1 of {len(whole)}" in whole[0]
    monkeypatch.setattr(pdf, "PART_SIZE", 3)
    parts = _pages(_pdf(trip))
    assert len(parts) > len(whole)
    for n, text in enumerate(parts, 1):
        assert f"Page {n}" in text and "PDF sections test · Timeline" in text
        assert " of " not in text.split("Page ")[-1]
    text = "\n".join(parts)
    assert text.count("Travellers:") == text.count("Shared from Run·dere") == 1
    assert "(continued)" in text.lower()
    at = [text.index(x) for x in ("Hotel Example", "Stop 1", "Stop 2", "Stop 3", "Stop 4",
                                  "Example Bistro", "Example Cabs")]
    assert at == sorted(at)


def test_parts_keep_every_item_and_no_empty_day(monkeypatch):
    monkeypatch.setattr(pdf, "PART_SIZE", 2)
    days = [{"heading": f"D{d}", "activities": [
        {"rows": [], "title": f"{d}{n}", "subtitle": ""} for n in range(k)]}
        for d, k in enumerate((1, 1, 3, 1))]
    parts = pdf._parts(days)
    assert [[(d["heading"], [a["title"] for a in d["activities"]]) for d in p] for p in parts] == [
        [("D0", ["00"])], [("D1", ["10"])], [("D2", ["20"])], [("D2 (continued)", ["21"])],
        [("D2 (continued)", ["22"])], [("D3", ["30"])]]
    assert pdf._parts([]) == [[]]


@pytest.fixture
def client(trip, monkeypatch):
    """Ada, signed in on the web."""
    from fastapi.testclient import TestClient
    from app import authn
    from app.config import settings
    from app.main import app
    monkeypatch.setattr(settings, "auth_required", True)
    with SessionLocal() as s:
        token = authn.issue_access_token(s.get(User, trip["a"]))
    return TestClient(app, headers={"Cookie": f"{settings.auth_cookie_name}={token}"}), {
        "Authorization": f"Bearer {token}"}


def test_one_pdf_at_a_time_and_the_rest_of_the_app_goes_on(trip, client, monkeypatch):
    import threading
    from app.main import app
    from fastapi.testclient import TestClient
    web, bearer = client
    began, go, answers = threading.Event(), threading.Event(), []
    real = pdf._add_maps

    def slow(days):
        began.set()
        assert go.wait(20)
        return real(days)
    monkeypatch.setattr(pdf, "_add_maps", slow)
    monkeypatch.setattr(pdf, "WAIT_SECONDS", 0.1)
    url = f"/trips/{trip['trip']}/timeline.pdf"
    first = threading.Thread(target=lambda: answers.append(web.get(url)))
    first.start()
    try:
        assert began.wait(20)
        if engine.dialect.name != "sqlite":                # no connection kept for a PDF
            assert engine.pool.checkedout() == 0
        assert web.get(f"/trips/{trip['trip']}").status_code == 200
        busy = web.get(url)
        assert (busy.status_code, busy.headers["retry-after"]) == (503, str(pdf.RETRY_SECONDS))
        assert pdf.BUSY in busy.text
        api = TestClient(app).get(f"/api/v1/trips/{trip['trip']}/timeline.pdf", headers=bearer)
        assert (api.status_code, api.json()["detail"]) == (503, pdf.BUSY)
        assert api.headers["retry-after"] == str(pdf.RETRY_SECONDS)
    finally:
        go.set()
        first.join(30)
    assert answers[0].status_code == 200 and answers[0].content.startswith(b"%PDF")
    assert web.get(url).status_code == 200                 # and the next one has its turn


def test_only_a_few_wait_for_their_pdf(monkeypatch):
    """Each one waiting holds a worker the rest of the app needs."""
    monkeypatch.setattr(pdf, "WAIT_SECONDS", 60)
    taken = 0
    try:
        while pdf._queue.acquire(blocking=False):
            taken += 1
        assert taken == pdf._MAX_WAITING + 1
        with pytest.raises(pdf.Busy):
            with pdf._one_at_a_time():
                pass
    finally:
        for _ in range(taken):
            pdf._queue.release()


def test_an_error_in_one_pdf_doesnt_hold_up_the_next(trip, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(pdf, "timeline_context", lambda *a: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            _pdf(trip)
    assert _pdf(trip).startswith(b"%PDF")


def test_a_tile_server_that_hangs_costs_one_pdf_so_much(trip, monkeypatch):
    """One limit for every map together, not one each."""
    import threading
    import time
    from app.config import settings
    from app.trips import maps
    _drives(trip, 6)
    release, asked = threading.Event(), []

    def hangs(*a):
        asked.append(a)
        release.wait(30)
    monkeypatch.setattr(settings, "map_tile_url", "http://tiles.example.test/{z}/{x}/{y}.png")
    monkeypatch.setattr(maps, "_tile", hangs)
    real = maps.TileTime
    monkeypatch.setattr(maps, "TileTime", lambda: real(0.5))
    began = time.monotonic()
    try:
        html = _html(trip)
    finally:
        release.set()
    assert time.monotonic() - began < 5
    assert html.count("data:image/png;base64,") == 8       # six drives, the trip, the flight: all drawn
    assert 0 < len(asked) <= 6                             # the first map's; no other map asked


def test_the_tile_limit_is_twenty_seconds():
    from app.trips import maps
    assert maps.TileTime().left == 20
