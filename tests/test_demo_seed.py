"""D-198 (YONDER-181): the demo server's sample data and its nightly roll-forward.
The seed writes three trips (under way, upcoming, past) through the app's own
paths without touching the network; the roll moves every date so they stay
current and is a no-op when they already are; the demo shows it all read-only."""
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    from fastapi.testclient import TestClient
    DEPS = True
except ImportError:
    DEPS = False

if DEPS:
    import pytest

    from app import authn, cli, demo, demo_seed, scope
    from app import models as m
    from app.config import settings
    from app.db import SessionLocal, engine
    from app.main import app

    m.Base.metadata.create_all(engine)
    settings.auth_cookie_secure = False
    client = TestClient(app)
    TODAY = date.today()

    @pytest.fixture()
    def seeded(monkeypatch):
        """A demo server's sample data for one test, written with the network cut."""
        import urllib.request

        def no_network(*a, **k):
            raise AssertionError("the demo seed must not touch the network")

        for k, v in (("demo_mode", True), ("demo_username", "demo-seed-t"),
                     ("demo_password", "pw"), ("auth_required", True)):
            monkeypatch.setattr(settings, k, v)
        with SessionLocal() as s:
            from planning.catalog import seed_catalog
            seed_catalog(s)
            demo.ensure_demo_user(s)
            with monkeypatch.context() as mp:
                mp.setattr(urllib.request, "urlopen", no_network)
                out = demo_seed.seed(s, replace=True, today=TODAY)
            uid = demo_seed._demo_user(s).id
        try:
            yield out, uid
        finally:
            with SessionLocal() as s:
                demo_seed._remove(s, s.get(m.User, uid))

    def _trips(s):
        return {t.external_ref: t for t in demo_seed.seeded_trips(s)}

    def _bearer(uid):
        with SessionLocal() as s:
            return {"Authorization": f"Bearer {authn.issue_access_token(s.get(m.User, uid))}"}

    # ------------------------------------------------------------------ seed
    def test_the_seed_writes_three_trips_around_today(seeded):
        out, uid = seeded
        assert out["seeded"] is True
        with SessionLocal() as s:
            t = _trips(s)
            lis, france, nyc = t["demo:lisbon"], t["demo:france"], t["demo:nyc"]
            d = lambda n: (TODAY + timedelta(days=n)).isoformat()
            assert (lis.start_date, lis.end_date) == (d(-1), d(3))          # under way
            assert france.start_date == d(21) and nyc.end_date == d(-58)
            assert all(x.owner_id == uid for x in t.values())
            topics = {f.topic for f in s.query(m.DiscoveryFinding).filter_by(trip_id=lis.id)}
            assert {"weather", "currency", "plugs", "language", "food", "events",
                    "safety", "language_local"} <= topics
            # Home (central London, Heathrow) is never researched; the trips are.
            assert not s.query(m.DiscoveryFinding).filter(
                m.DiscoveryFinding.trip_id.in_([x.id for x in t.values()]),
                m.DiscoveryFinding.place_key.like("GB%")).count()
            fr = {f.place_key for f in s.query(m.DiscoveryFinding).filter_by(trip_id=france.id)}
            assert {"FR", "FR:Paris", "FR:Nice"} <= fr
            jane = s.get(m.TravelerIdentity, s.get(m.User, uid).traveler_id)
            assert (jane.display_name, jane.nationality, jane.base_currency) == (
                "Jane Doe", "GB", "GBP")
            homes = {(h.kind, h.iata, h.radius_km) for h in
                     s.query(m.HomeProfile).filter_by(traveler_id=jane.id)}
            assert homes == {("residence", None, 10.0), ("home_airport", "LHR", 50.0)}
            assert s.query(m.DiscoveryItem).filter_by(trip_id=lis.id).count() >= 5
            assert s.query(m.PackingItem).filter_by(trip_id=france.id, user_id=uid).count()
            assert s.query(m.TripExpense).filter_by(trip_id=nyc.id).count() == 4
            assert s.query(m.TripBudgetItem).filter_by(trip_id=nyc.id).count() == 3
            assert s.query(m.JournalEntry).filter_by(owner_id=uid).count() == 4
            caps = s.query(m.TravelItem).filter_by(owner_id=uid).all()
            assert sorted(c.item_type for c in caps) == [
                "event", "event", "event", "event", "event", "flight", "flight",
                "ground_transport", "lodging"]
            # The drive from Paris to Nice carries its route line, no router needed.
            drive = next(a for a in s.query(m.TripActivity).filter_by(trip_id=france.id)
                         if a.type == "drive")
            assert drive.geo["route"]["polyline"]
            # Its Map button opens the saved directions, not a text search.
            from app.trips.types import map_url
            assert map_url("drive", drive.values) == "https://maps.app.goo.gl/SWTsFzrYAUioGcgJ7"
            # Seeding again does nothing unless asked to replace.
            assert demo_seed.seed(s, today=TODAY)["seeded"] is False

    def test_the_seed_doesnt_leave_editing_on(seeded):
        _, uid = seeded
        with SessionLocal() as s:
            trip = _trips(s)["demo:lisbon"]
            assert not scope.can_edit_trip(s, s.get(m.User, uid), trip)

    # ------------------------------------------------------------------ roll
    def test_the_roll_moves_every_date_and_is_idempotent(seeded):
        _, uid = seeded
        later = TODAY + timedelta(days=3)
        with SessionLocal() as s:
            lis = _trips(s)["demo:lisbon"]
            # (Livraria Lello is filed undated, YONDER-351: nothing to move.)
            before_act = sorted(a.starts_at for a in
                                s.query(m.TripActivity).filter_by(trip_id=lis.id)
                                if a.starts_at)
            before_journal = sorted(j.entry_date for j in
                                    s.query(m.JournalEntry).filter_by(owner_id=uid))
            assert demo_seed.drift(s, TODAY) == 0 and demo_seed.drift(s, later) == 3
            assert demo_seed.roll(s, later) == {"rolled": 3}
            s.expire_all()
            lis = _trips(s)["demo:lisbon"]
            assert lis.start_date == (later - timedelta(days=1)).isoformat()
            after_act = sorted(a.starts_at for a in
                               s.query(m.TripActivity).filter_by(trip_id=lis.id)
                               if a.starts_at)
            shift = lambda v: (date.fromisoformat(v[:10]) + timedelta(days=3)).isoformat() + v[10:]
            assert after_act == [shift(v) for v in before_act]           # times kept
            a = s.query(m.TripActivity).filter(m.TripActivity.trip_id == lis.id,
                                               m.TripActivity.starts_at != "").first()
            assert a.values["when"] == a.starts_at
            assert sorted(j.entry_date for j in s.query(m.JournalEntry).filter_by(
                owner_id=uid)) == [shift(v) for v in before_journal]
            # The waiting captures are rebuilt, not doubled.
            assert s.query(m.TravelItem).filter_by(owner_id=uid).count() == 9
            assert s.query(m.IngestBatch).filter_by(user_id=uid).count() == 8
            # Again the same day: nothing to do.
            assert demo_seed.roll(s, later) == {"rolled": 0}

    def test_the_seed_captures_come_from_several_channels_and_stay_fictional(seeded):
        # YONDER-391: web, forwarded email (JSON-LD and .ics) and Calendar captures,
        # all read without AI; the one flight booking is a return (D-266).
        _, uid = seeded
        with SessionLocal() as s:
            batches = s.query(m.IngestBatch).filter_by(user_id=uid).all()
            assert sorted((b.payload or {}).get("capture_channel") for b in batches) == [
                "email", "email", "gcal", "web", "web", "web", "web", "web"]
            items = s.query(m.TravelItem).filter_by(owner_id=uid).all()
            assert {i.extraction["extractor"] for i in items} == {"jsonld", "ical", "gcal"}
            assert all(i.status["extract"] == "ok" for i in items)
            assert [i.item_type for i in items].count("flight") == 2
            refs = {i.extraction["payload"].get("booking_reference") for i in items}
            assert {"DEMO-TK9", "DEMO-TH4", "DEMO-EV7", "DEMO-RL2"} <= refs
            # Seeding again without --replace, or rolling the same day, adds nothing.
            assert demo_seed.seed(s, today=TODAY)["seeded"] is False
            assert demo_seed.roll(s, TODAY) == {"rolled": 0}
            assert s.query(m.IngestBatch).filter_by(user_id=uid).count() == 8

    def test_the_seed_files_places_into_lists(seeded):
        _, uid = seeded
        with SessionLocal() as s:
            lists = {x.name: x for x in s.query(m.PlaceList).filter_by(owner_id=uid)}
            assert set(lists) == {"Eat well", "Rainy-day ideas", "Japan next"}
            names = {p.id: p.name for p in s.query(m.SavedPlace).filter_by(owner_id=uid)}

            def members(n):
                return {names[x.place_id] for x in s.query(m.PlaceListMember).filter_by(
                    list_id=lists[n].id)}

            assert "Cervejaria Ramiro" in members("Eat well")
            assert members("Japan next") == {"Fushimi Inari Taisha", "Hoshinoya Kyoto"}
            assert "Pastelaria Versailles" in members("Eat well") & members("Rainy-day ideas")
            # The roll leaves the lists alone.
            n = s.query(m.PlaceListMember).filter_by(owner_id=uid).count()
            demo_seed.roll(s, TODAY + timedelta(days=2))
            assert s.query(m.PlaceList).filter_by(owner_id=uid).count() == 3
            assert s.query(m.PlaceListMember).filter_by(owner_id=uid).count() == n

    def test_the_theme_rotates_daily_and_stays_a_valid_theme(seeded):
        from unittest import mock

        from app import themes
        _, uid = seeded
        travel = [t for t in themes.ids() if t != themes.BASE]
        assert travel
        with SessionLocal() as s:
            seen = []
            for n in range(len(travel) + 1):
                day = TODAY + timedelta(days=n)
                demo_seed.roll(s, day)
                s.expire_all()
                theme = s.get(m.User, uid).ui_theme
                assert theme == travel[day.toordinal() % len(travel)]
                assert themes.is_known(theme) and theme != themes.BASE
                seen.append(theme)
            assert set(seen[:len(travel)]) == set(travel)         # a full cycle
            # An unreadable manifest leaves the theme alone.
            with mock.patch.object(themes, "ids", side_effect=OSError("gone")):
                assert demo_seed.rotate_theme(s, TODAY + timedelta(days=1)) is None
            s.expire_all()
            assert s.get(m.User, uid).ui_theme == seen[-1]

    def _seed_51(uid, day):
        """What the apps test 5.1 against (YONDER-425), checked on `day`'s dates."""
        from app import trip_themes
        from app.trips import trip_preferences
        d = lambda n: (day + timedelta(days=n)).isoformat()
        with SessionLocal() as s:
            t = _trips(s)
            lis, france = t["demo:lisbon"], t["demo:france"]
            # A theme suggestion on every trip, keyed so a page view keeps it.
            for trip in t.values():
                assert trip.theme_suggestion and trip.theme_suggestion_key == \
                    trip_themes.fingerprint(trip_themes.inputs(s, trip),
                                            trip_themes.months(trip), trip_themes._pool())
            # The roster's combined constraints (D-251): Jane's and Sam's.
            food = trip_preferences.combined_values(s, lis.id)["food"]
            assert "vegetarian" in food["dietary_restrictions"] and food["allergies"]
            # One timed proposal, one firm item with a proposal (D-252).
            acts = {a.values.get("name"): a for a in s.query(m.TripActivity)
                    .filter(m.TripActivity.trip_id.in_([lis.id, france.id]))}
            lello, orsay = acts["Livraria Lello"], acts["Musée d'Orsay"]
            assert (lello.starts_at, lello.proposed_start) == ("", f"{d(3)}T09:30")
            assert (orsay.starts_at, orsay.proposed_start) == (f"{d(22)}T10:00",
                                                               f"{d(22)}T14:00")
            assert s.query(m.PackingTemplate).filter_by(user_id=uid).count() == 1
            items = {i.extraction["payload"].get("booking_reference"): i
                     for i in s.query(m.TravelItem).filter_by(owner_id=uid)}
            assert items["DEMO-FD8"].review["action_taken"] == "ignored"
            assert items["DEMO-OP5"].trip_id == france.id
        h = _bearer(uid)
        rv = client.get("/api/v1/review", headers=h).json()
        # The return flight is ready and would start a Japan trip; the other
        # Tokyo bookings wait for one.
        assert (rv["counts"]["waiting"], rv["counts"]["ready"], rv["counts"]["all"]) == (5, 3, 9)
        # The demo's own people (D-265), and one fare on both flights, shown as
        # each flight's share (D-266).
        with SessionLocal() as s:
            assert {t.owner_id for t in s.query(m.TravelerIdentity).filter(
                m.TravelerIdentity.display_name.in_(demo_seed._PEOPLE_NAMES))} == {uid}
            legs = [i.id for i in s.query(m.TravelItem).filter_by(owner_id=uid,
                                                                    item_type="flight")]
        for iid in legs:
            writes = [w["text"] for w in client.get(f"/api/v1/review/{iid}",
                                                    headers=h).json()["writes"]]
            assert any("its share of GBP 1,240.00 across 2 flights" in w for w in writes), writes
        costs = {}
        for ref in ("DEMO-TH4", "DEMO-OP5"):
            with SessionLocal() as s:
                iid = next(i.id for i in s.query(m.TravelItem).filter_by(owner_id=uid)
                           if i.extraction["payload"].get("booking_reference") == ref)
            costs[ref] = client.get(f"/api/v1/review/{iid}", headers=h).json()
        hotel, opera = costs["DEMO-TH4"], costs["DEMO-OP5"]
        assert hotel["costs"]["priced"] and hotel["costs"]["paid"]
        assert {f["path"]: f["value"] for f in hotel["fields"]}["/payment/due_date"] == \
            (day + timedelta(days=91)).isoformat()
        paid = {f["path"]: f["value"] for f in opera["fields"]}["/payment/paid/amount"]
        assert opera["costs"]["priced"] and float(paid) == 0 and opera["costs"]["payers"]

    def test_the_seed_has_the_51_data_and_the_roll_keeps_it(seeded):
        """YONDER-425: what the apps test 5.1 against, still there after a page
        view (no model to ask) and after the roll moves every trip a month on."""
        _, uid = seeded
        _seed_51(uid, TODAY)
        with SessionLocal() as s:                 # a page view leaves the suggestion
            from app import trip_themes
            for trip in demo_seed.seeded_trips(s):
                trip_themes.ensure(s, trip, uid)
            assert not trip_themes._running
        later = TODAY + timedelta(days=40)       # new months for every trip
        with SessionLocal() as s:
            assert demo_seed.roll(s, later) == {"rolled": 40}
        _seed_51(uid, later)
        with SessionLocal() as s:                # --replace starts the profiles over
            assert demo_seed.seed(s, replace=True, today=TODAY)["seeded"] is True
            people = [t.id for t in s.query(m.TravelerIdentity).filter(
                m.TravelerIdentity.display_name.in_(demo_seed._PEOPLE_NAMES))]
            assert s.query(m.DiscoveryProfile).filter(
                m.DiscoveryProfile.traveler_id.in_(people)).count() == 2

    def test_replace_leaves_no_strays(seeded):
        _, uid = seeded
        mods = (m.PlaceList, m.PlaceListMember, m.SavedPlace, m.TravelItem)
        with SessionLocal() as s:
            before = [s.query(mod).filter_by(owner_id=uid).count() for mod in mods]
            assert demo_seed.seed(s, replace=True, today=TODAY)["seeded"] is True
            assert [s.query(mod).filter_by(owner_id=uid).count() for mod in mods] == before
            assert s.query(m.IngestBatch).filter_by(user_id=uid).count() == 8
            demo_seed._remove(s, s.get(m.User, uid))
            assert not any(s.query(mod).filter_by(owner_id=uid).count() for mod in mods)
            assert not s.query(m.IngestBatch).filter_by(user_id=uid).count()

    def test_the_seed_journal_times_are_local_to_the_place(seeded):
        # D-224 (YONDER-355): "10:15 PM, first night in Lisbon" is Lisbon time. The
        # API returns UTC instants, and they convert back to the written time.
        from datetime import datetime
        from zoneinfo import ZoneInfo
        _, uid = seeded
        rows = client.get("/api/v1/journal", headers=_bearer(uid)).json()
        rows = rows if isinstance(rows, list) else rows["entries"]
        want = {body: (key, hm) for key, _, hm, body, _ in demo_seed.JOURNAL}
        assert len(rows) == len(want)
        for r in rows:
            key, hm = want[r["body"]]
            assert r["captured_at"].endswith("Z")
            assert r["captured_tz"] == demo_seed.JOURNAL_ZONES[key]
            at = datetime.fromisoformat(r["captured_at"])
            local = at.astimezone(ZoneInfo(demo_seed.JOURNAL_ZONES[key]))
            assert local.strftime("%H:%M") == hm

    def test_the_seed_saves_janes_places_and_the_roll_moves_the_visit(seeded):
        # YONDER-351: Notebook → Places isn't empty on the demo.
        _, uid = seeded
        h = _bearer(uid)
        got = client.get("/api/v1/places", headers=h).json()
        rows = got["places"] if isinstance(got, dict) else got
        assert len(rows) == 13
        with SessionLocal() as s:
            trips = _trips(s)
            by = {p.name: p for p in s.query(m.SavedPlace).filter_by(owner_id=uid)}
            assert by["Pastelaria Versailles"].lat is None            # "Needs a pin"
            assert by["Fushimi Inari Taisha"].priority == "must"
            assert by["Hoshinoya Kyoto"].activity_type == "lodging"
            katz = by["Katz's Delicatessen"]
            assert katz.visited_on == (TODAY - timedelta(days=61)).isoformat()
            filed = {(by_id.name, f.trip_id) for f in s.query(m.SavedPlaceFiling).filter_by(
                owner_id=uid) for by_id in by.values() if by_id.id == f.place_id}
            assert filed == {("Livraria Lello", trips["demo:lisbon"].id),
                             ("Musée Matisse", trips["demo:france"].id)}
            later = TODAY + timedelta(days=3)
            assert demo_seed.roll(s, later) == {"rolled": 3}
            s.expire_all()
            assert s.get(m.SavedPlace, katz.id).visited_on == (
                TODAY - timedelta(days=58)).isoformat()
        # Still read-only: no edit, delete or filing.
        pid = rows[0]["id"]
        assert client.patch(f"/api/v1/places/{pid}", json={"todo": "x"}, headers=h).status_code == 403
        assert client.delete(f"/api/v1/places/{pid}", headers=h).status_code == 403

    def test_shift_keeps_times_and_ignores_non_dates():
        assert demo_seed._shift("2031-02-27T09:30", 2) == "2031-03-01T09:30"
        assert demo_seed._shift("2031-02-27", -1) == "2031-02-26"
        assert demo_seed._shift(None, 3) is None and demo_seed._shift("soon", 3) == "soon"

    # ------------------------------------------------------------------ shown read-only
    def test_the_demo_shows_the_sample_trips_read_only(seeded):
        _, uid = seeded
        h = _bearer(uid)
        with SessionLocal() as s:
            lis = _trips(s)["demo:lisbon"]
        d = client.get("/api/v1/dashboard", headers=h).json()
        assert d["next_activity"] and d["in_progress"]        # Today has a next moment and a stay
        snap = client.get(f"/api/v1/trips/{lis.id}", headers=h).json()
        assert (snap["trip"]["my_role"], snap["trip"]["can_edit"]) == ("owner", False)
        assert snap["places"] and snap["discovery"] and snap["discovery_items"]
        page = client.get(f"/trips/{lis.id}", headers=h).text
        assert "Pastéis de Belém" in page and "Casa do Miradouro" in page
        assert "+ Add activity" not in page and "Run discovery" not in page
        r = client.post(f"/api/v1/trips/{lis.id}/activities",
                        json={"type": "note", "values": {"title": "x"}}, headers=h)
        assert r.status_code == 403

    def _write_controls(html: str) -> list[str]:
        """Controls that would send a write, or open a form for one. Sign out is
        the demo's one allowed write; a cost's "View" opens read-only."""
        import re
        found = re.findall(r'hx-post="([^"]+)"', html)
        found += re.findall(r'hx-get="([^"]*(?:/edit|/new|to-timeline)[^"]*)"', html)
        found += re.findall(r'href="(/trips/new[^"]*)"', html)
        found += re.findall(r'<form[^>]*method="post"[^>]*action="([^"]+)"', html, re.I)
        return [f for f in found if f != "/logout" and not re.search(r"/costs/.*/edit$", f)]

    def test_the_demo_offers_no_write_controls(seeded, monkeypatch):
        # YONDER-261 (D-198): the demo refuses every write, so it doesn't offer one.
        _, uid = seeded
        h = _bearer(uid)
        with SessionLocal() as s:
            ids = [t.id for t in demo_seed.seeded_trips(s)]
        pages = ["/", "/trips", "/trips?status=past", "/journal", "/places", "/capture",
                 *(f"/trips/{i}" for i in ids)]
        for path in pages:
            html = client.get(path, headers=h).text
            assert _write_controls(html) == [], path
        france = client.get(f"/trips/{_france_id()}", headers=h).text
        assert "yn-pack-row" in france and "Not packed" in france    # packing still shows
        assert "yn-item" in france                                    # and the Discover rows

        # The same pages on a real server still offer them to the trip's owner.
        monkeypatch.setattr(settings, "demo_mode", False)
        assert "yn-tcard-edit" in client.get("/trips", headers=h).text
        france = client.get(f"/trips/{_france_id()}", headers=h).text
        assert "/pack-item/" in france and "/discovery-item/" in france and "/lock" in france
        assert "＋ Journal note" in client.get("/", headers=h).text

    def _france_id():
        with SessionLocal() as s:
            return _trips(s)["demo:france"].id

    # ------------------------------------------------------------------ cli
    def test_the_cli_refuses_outside_a_demo_server(capsys):
        assert settings.demo_mode is False
        assert cli.main(["demo-seed"]) == 1
        assert "not a demo server" in capsys.readouterr().out
