"""SPEC-8 §15, D-259 (YONDER-417) — Match my next trip. The local model proposes a
trip's theme from its destinations and months only, in the background; whoever
edits the trip can override it; the person's own trips decide, never a view-only
share. Invented people, trips and stays; real airport codes (demo data rule)."""
import json
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import themes, trip_themes  # noqa: E402

try:
    from fastapi.testclient import TestClient
    DEPS = True
except ImportError:
    DEPS = False


def test_months_span_the_trip_across_a_new_year():
    t = NS(start_date="2031-12-18", end_date="2032-01-10")
    assert trip_themes.months(t) == ["December 2031", "January 2032"]
    assert trip_themes.months(NS(start_date=None, end_date=None)) == []


def test_the_model_must_answer_with_an_installed_theme(monkeypatch):
    from ai import client
    pool = [{"id": "coast", "name": "Coast", "tags": ["beach"]},
            {"id": "metro", "name": "Metro", "tags": ["city"]}]
    seen = {}

    def fake(llm, messages, schema, **kw):
        seen["schema"] = schema
        return NS(content=json.dumps({"theme": "coast"}))
    monkeypatch.setattr(client, "chat_json", fake)
    assert trip_themes.ask(object(), ["Rio de Janeiro, BR"], ["December 2031"], pool) == "coast"
    assert seen["schema"]["properties"]["theme"]["enum"] == ["coast", "metro"]
    monkeypatch.setattr(client, "chat_json",
                        lambda *a, **k: NS(content=json.dumps({"theme": "jungle"})))
    assert trip_themes.ask(object(), ["Somewhere, XX"], ["May 2031"], pool) is None


def test_work_is_chosen_never_proposed():
    """D-260 (YONDER-423): Work is installed and choosable, but `match: false`
    keeps it out of the model's pool, and out of the fingerprint, so installing
    it doesn't make every trip ask again."""
    assert "work" in themes.ids()
    pool = trip_themes._pool()
    assert "work" not in [t["id"] for t in pool] and "metro" in [t["id"] for t in pool]
    everything = [t for t in themes.manifest("")["themes"] if t["id"] != themes.BASE]
    assert [t["id"] for t in everything if not t["match"]] == ["work"]
    before = [t for t in everything if t["id"] != "work"]
    assert (trip_themes.fingerprint(["Rio de Janeiro, BR"], ["December 2031"], pool)
            == trip_themes.fingerprint(["Rio de Janeiro, BR"], ["December 2031"], before))
    # Surprise me (D-257) still rotates through it.
    from datetime import date
    assert "work" in {themes.rotation("someone", date(2031, 1, 1 + d)) for d in range(len(everything))}


def test_vegas_is_offered_to_the_model_with_what_it_is_for():
    """D-303: unlike Work, the destination says it, so Vegas is in the pool, and
    its listing says casino cities so other cities keep Metro."""
    vegas = next(t for t in trip_themes._pool() if t["id"] == "vegas")
    assert "Las Vegas" in vegas["description"] and "casino" in vegas["tags"]


if DEPS:
    from app import authn
    from app.config import settings
    from app.db import SessionLocal, engine
    from app.main import app
    from app.models import (Base, ServerSetting, TravelerIdentity, Trip, TripActivity,
                            TripMember, TripTraveler, User)

    Base.metadata.create_all(engine)
    settings.auth_cookie_secure = False
    client = TestClient(app)
    TRAVEL = [t for t in themes.ids() if t != themes.BASE]

    @pytest.fixture(autouse=True)
    def _clean_cache():
        trip_themes.forget()
        trip_themes._tried.clear()
        yield
        trip_themes.forget()

    @pytest.fixture()
    def world(monkeypatch):
        """Ana owns a trip to Rio (flights London -> Rio -> London) and is on the
        roster of Ben's Lisbon trip (stays only). Cy shared a sooner trip with Ana
        to view only. No real AI: the endpoint and the model are fakes."""
        monkeypatch.setattr(settings, "auth_required", True)
        tag = uuid.uuid4().hex[:6]
        with SessionLocal() as s:
            s.query(ServerSetting).filter_by(key=themes.DEFAULT_KEY).delete()
            tv = TravelerIdentity(display_name=f"Mnt Ana {tag}", kind="guest")
            s.add(tv)
            s.flush()
            ana = User(username=f"mnt-ana-{tag}", auth_source="local", traveler_id=tv.id,
                       ui_theme="next-trip")
            ben = User(username=f"mnt-ben-{tag}", auth_source="local")
            cy = User(username=f"mnt-cy-{tag}", auth_source="local")
            s.add_all([ana, ben, cy])
            s.flush()
            rio = Trip(name=f"Ana's 40th {tag}", notes="Surprise for Ana's sister",
                       source="manual", owner_id=ana.id,
                       start_date="2031-12-18", end_date="2031-12-28")
            lisbon = Trip(name=f"Mnt Lisbon {tag}", source="manual", owner_id=ben.id,
                          start_date="2032-03-01", end_date="2032-03-05")
            shared = Trip(name=f"Mnt shared {tag}", source="manual", owner_id=cy.id,
                          start_date="2031-11-01", end_date="2031-11-03", theme=TRAVEL[0])
            s.add_all([rio, lisbon, shared])
            s.flush()
            s.add_all([
                TripActivity(trip_id=rio.id, type="flight", starts_at="2031-12-18T21:00",
                             values={"from": "LHR", "to": "GIG"}),
                TripActivity(trip_id=rio.id, type="flight", starts_at="2031-12-28T22:00",
                             values={"from": "GIG", "to": "LHR"}),
                TripActivity(trip_id=lisbon.id, type="lodging", starts_at="2032-03-01T15:00",
                             values={"name": "Casa Exemplo"},
                             geo={"points": [{"role": "place", "label": "Casa Exemplo",
                                              "lat": 38.71, "lon": -9.14, "source": "photon",
                                              "address": "1 Rua Exemplo, Lisbon, PT"}]}),
                TripTraveler(trip_id=lisbon.id, traveler_id=tv.id),
                TripMember(trip_id=shared.id, user_id=ana.id),
            ])
            s.commit()
            ids = {"ana": ana.id, "ben": ben.id, "cy": cy.id, "rio": rio.id,
                   "lisbon": lisbon.id, "shared": shared.id, "tv": tv.id, "tag": tag}
        prompts = []

        def fake_chat(llm, messages, schema, **kw):
            prompts.append(messages[0]["content"])
            return NS(content=json.dumps({"theme": TRAVEL[1]}))
        from ai import client as ai_client

        from app import ai
        monkeypatch.setattr(ai_client, "chat_json", fake_chat)
        monkeypatch.setattr(ai, "endpoint", lambda feature, user_id=None: object())
        yield ids, prompts
        with SessionLocal() as s:
            for tid in (ids["rio"], ids["lisbon"], ids["shared"]):
                s.query(TripActivity).filter_by(trip_id=tid).delete()
                s.query(TripTraveler).filter_by(trip_id=tid).delete()
                s.query(TripMember).filter_by(trip_id=tid).delete()
                s.query(Trip).filter_by(id=tid).delete()
            s.query(User).filter(User.username.like(f"mnt-%-{tag}")).delete(
                synchronize_session=False)
            s.query(TravelerIdentity).filter_by(id=ids["tv"]).delete()
            s.query(ServerSetting).filter_by(key=themes.DEFAULT_KEY).delete()
            s.commit()

    def test_destinations_are_places_only(world):
        ids, _ = world
        with SessionLocal() as s:
            rio, lisbon = s.get(Trip, ids["rio"]), s.get(Trip, ids["lisbon"])
            assert trip_themes.destinations(s, rio) == ["Rio De Janeiro, BR"]
            assert trip_themes.destinations(s, lisbon) == ["Lisbon, PT"]

    def test_the_proposal_is_made_once_from_places_and_months(world):
        ids, prompts = world
        assert trip_themes.refresh(ids["rio"], ids["ana"]) == TRAVEL[1]
        assert trip_themes.refresh(ids["rio"], ids["ana"]) == TRAVEL[1]
        assert len(prompts) == 1                                 # cached by fingerprint
        p = prompts[0]
        assert "Rio De Janeiro, BR" in p and "December 2031" in p
        for private in ("Ana", "40th", "sister", "London"):       # no people, name, notes, home
            assert private not in p, private
        with SessionLocal() as s:
            s.get(Trip, ids["rio"]).end_date = "2032-01-02"     # now spans January too
            s.commit()
        trip_themes.refresh(ids["rio"], ids["ana"])
        assert len(prompts) == 2 and "January 2032" in prompts[1]

    def test_with_ai_off_there_is_no_proposal(world, monkeypatch):
        ids, prompts = world
        from app import ai
        monkeypatch.setattr(ai, "endpoint", lambda feature, user_id=None: None)
        assert trip_themes.refresh(ids["rio"], ids["ana"]) is None and prompts == []

    def test_a_page_never_waits_for_the_model(world, monkeypatch):
        ids, prompts = world
        started = []
        monkeypatch.setattr(trip_themes.threading, "Thread",
                            lambda **kw: NS(start=lambda: started.append(kw["args"])))
        with SessionLocal() as s:
            ana = s.get(User, ids["ana"])
            assert trip_themes.for_next_trip(s, ana, "2031-12-01T09:00") is None
        assert prompts == [] and started == [(ids["rio"], ids["ana"])]

    def test_only_your_own_trips_count_not_a_view_only_share(world):
        ids, _ = world
        with SessionLocal() as s:
            ana = s.get(User, ids["ana"])
            assert trip_themes.next_trip(s, ana, "2031-10-30T09:00").id == ids["rio"]
            assert trip_themes.next_trip(s, ana, "2031-12-20T09:00").id == ids["rio"]  # ongoing
            assert trip_themes.next_trip(s, ana, "2032-01-15T09:00").id == ids["lisbon"]

    def test_the_order_trip_then_proposal_then_yours_then_the_default(world, monkeypatch):
        from datetime import datetime

        from app import clock
        ids, _ = world
        trip_themes.refresh(ids["rio"], ids["ana"])

        def at(when):
            monkeypatch.setattr(clock, "now_for", lambda session, user, **k: when)
            trip_themes.forget()
        with SessionLocal() as s:
            ana = s.get(User, ids["ana"])
            at(datetime(2031, 12, 1, 9))
            assert themes.for_account(ana, s) == TRAVEL[1]            # the proposal
            s.get(Trip, ids["rio"]).theme = TRAVEL[2]
            s.commit()
            at(datetime(2031, 12, 1, 9))
            assert themes.for_account(ana, s) == TRAVEL[2]            # the trip's own
            at(datetime(2033, 1, 1, 9))                               # no trip ahead
            ana.theme_fallback = TRAVEL[0]
            assert themes.for_account(ana, s) == TRAVEL[0]            # yours
            ana.theme_fallback = None
            themes.set_default_choice(s, "next-trip", None)
            assert themes.for_account(ana, s) == themes.BASE          # never loops

    def test_the_apps_choose_it_and_override_a_trip(world):
        ids, _ = world
        with SessionLocal() as s:
            heads = {n: {"Authorization": f"Bearer {authn.issue_access_token(s.get(User, ids[n]))}"}
                     for n in ("ana", "cy")}
        r = client.patch("/api/v1/auth/me", headers=heads["ana"],
                         json={"ui_theme": "next-trip", "theme_fallback": "random"})
        assert r.status_code == 200 and r.json()["theme_fallback"] == "random"
        assert client.patch("/api/v1/auth/me", headers=heads["ana"],
                            json={"theme_fallback": "next-trip"}).status_code == 422
        r = client.patch(f"/api/v1/trips/{ids['rio']}", headers=heads["ana"],
                         json={"theme": TRAVEL[0]})
        assert r.status_code == 200 and r.json()["theme"] == TRAVEL[0]
        assert client.patch(f"/api/v1/trips/{ids['rio']}", headers=heads["ana"],
                            json={"theme": "jungle"}).status_code == 422
        assert client.patch(f"/api/v1/trips/{ids['rio']}", headers=heads["cy"],
                            json={"theme": TRAVEL[0]}).status_code == 404
        r = client.patch(f"/api/v1/trips/{ids['rio']}", headers=heads["ana"], json={"theme": ""})
        assert r.json()["theme"] is None
        assert "theme_next_trip" in client.get("/api/v1/auth/methods").json()["capabilities"]

    def test_work_can_be_chosen_everywhere_a_theme_is(world):
        """D-260: not proposed, but a person, a trip editor and an admin can all
        choose Work; the API serves it without the server-side match flag."""
        ids, prompts = world
        with SessionLocal() as s:
            head = {"Authorization": f"Bearer {authn.issue_access_token(s.get(User, ids['ana']))}"}
        r = client.patch("/api/v1/auth/me", headers=head,
                         json={"ui_theme": "work"})
        assert r.status_code == 200 and r.json()["resolved_theme"] == "work"
        r = client.patch("/api/v1/auth/me", headers=head,
                         json={"ui_theme": "next-trip", "theme_fallback": "work"})
        assert r.status_code == 200 and r.json()["theme_fallback"] == "work"
        r = client.patch(f"/api/v1/trips/{ids['rio']}", headers=head, json={"theme": "work"})
        assert r.status_code == 200 and r.json()["theme"] == "work"
        with SessionLocal() as s:
            themes.set_default_choice(s, "work", None)
            assert themes.default_choice(s) == "work"
        served = {t["id"]: t for t in client.get("/api/v1/themes", headers=head).json()["themes"]}
        assert "work" in served and "match" not in served["work"]
        trip_themes.refresh(ids["lisbon"])
        assert prompts and all("- work:" not in p for p in prompts)

    def test_the_trip_form_offers_and_saves_a_theme(world):
        ids, _ = world
        with SessionLocal() as s:
            ck = {settings.auth_cookie_name: authn.issue_access_token(s.get(User, ids["ana"]))}
        form = client.get(f"/trips/{ids['rio']}/edit", cookies=ck).text
        assert 'name="theme"' in form and "As proposed" in form
        r = client.post(f"/trips/{ids['rio']}", cookies=ck,
                        data={"name": "Rio", "start": "2031-12-18", "end": "2031-12-28",
                              "theme": TRAVEL[0]}, follow_redirects=False)
        assert r.status_code in (200, 303)
        with SessionLocal() as s:
            assert s.get(Trip, ids["rio"]).theme == TRAVEL[0]

    def test_a_stay_with_only_a_pin_still_gives_its_town(world, monkeypatch):
        """A pin dropped without an address: the background lookup asks which
        town it is in (as Discover does), so the trip still gets a proposal."""
        from app.trips import routes
        ids, prompts = world
        with SessionLocal() as s:
            a = s.query(TripActivity).filter_by(trip_id=ids["lisbon"]).one()
            a.geo = {"points": [{"role": "place", "label": "Casa Exemplo",
                                 "lat": 41.74, "lon": -70.06, "source": "link"}]}
            s.commit()
        monkeypatch.setattr(routes, "_photon", lambda: NS(
            reverse=lambda lat, lon: {"country_code": "us", "locality": "Brewster"},
            geocode_place=lambda geo: None, geocode_freeform=lambda text: None))
        assert trip_themes.refresh(ids["lisbon"], ids["ana"]) == TRAVEL[1]
        assert "Brewster, US" in prompts[-1] and "Casa Exemplo" not in prompts[-1]

    def test_a_page_view_never_asks_photon(world, monkeypatch):
        from app.trips import routes
        ids, _ = world
        monkeypatch.setattr(routes, "_photon", lambda: (_ for _ in ()).throw(AssertionError))
        monkeypatch.setattr(trip_themes.threading, "Thread",
                            lambda **kw: NS(start=lambda: None))
        with SessionLocal() as s:
            trip_themes.ensure(s, s.get(Trip, ids["lisbon"]), ids["ana"])
