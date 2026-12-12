"""D-265 (YONDER-428 part 2): travellers belong to someone, and each person sees
only their own people: themselves, the travellers on trips they own, share or
travel on (and the users they travel with), and the ones they created. Never
another account's guests, in a picker, an add-by-id, a quick-add by name or a
ticket's name match. Names are unique per owner. Migration 0062 backfills the
owners; account deletion hands owned guests on or drops them."""
import sys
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

    from app import authn, scope
    from app.config import settings
    from app.db import SessionLocal, engine
    from app.main import app
    from app.models import (Base, TravelerIdentity, TravelItem, Trip, TripTraveler, User)

    Base.metadata.create_all(engine)
    settings.auth_cookie_secure = False
    client = TestClient(app)
    P = "TS "                                  # every name here starts with it

    def _wipe(s):
        uids = [u.id for u in s.query(User).filter(User.username.like("ts-%"))]
        tids = [t.id for t in s.query(Trip).filter(Trip.name.like(P + "%"))]
        s.query(TravelItem).filter(TravelItem.owner_id.in_(uids)).delete(
            synchronize_session=False)
        s.query(TripTraveler).filter(TripTraveler.trip_id.in_(tids)).delete(
            synchronize_session=False)
        s.query(Trip).filter(Trip.id.in_(tids)).delete(synchronize_session=False)
        s.query(User).filter(User.id.in_(uids)).delete(synchronize_session=False)
        s.query(TravelerIdentity).filter(TravelerIdentity.display_name.like(P + "%")).delete(
            synchronize_session=False)
        s.commit()

    @pytest.fixture()
    def w():
        """Ann and Bob each have a trip and a guest of their own. Cara travels
        on Ann's trip. Dee is an admin on no trip. Nobody owns "TS Orphan"."""
        with SessionLocal() as s:
            _wipe(s)
            t = {n: TravelerIdentity(display_name=P + n, kind="guest")
                 for n in ("Ann", "Bob", "Cara", "Dee", "Orphan")}
            s.add_all(t.values()); s.flush()
            u = {n.lower(): User(username=f"ts-{n.lower()}", auth_source="local",
                                 traveler_id=t[n].id, is_admin=(n == "Dee"))
                 for n in ("Ann", "Bob", "Cara", "Dee")}
            s.add_all(u.values()); s.flush()
            for n in ("Ann", "Bob", "Cara", "Dee"):
                t[n].owner_id = u[n.lower()].id
            ann_guest = TravelerIdentity(display_name=P + "Mum", owner_id=u["ann"].id)
            bob_guest = TravelerIdentity(display_name=P + "Bob's Guest", owner_id=u["bob"].id)
            s.add_all([ann_guest, bob_guest]); s.flush()
            ta = Trip(name=P + "Ann's", owner_id=u["ann"].id)
            tb = Trip(name=P + "Bob's", owner_id=u["bob"].id)
            s.add_all([ta, tb]); s.flush()
            s.add_all([TripTraveler(trip_id=ta.id, traveler_id=t["Ann"].id, role="self"),
                       TripTraveler(trip_id=ta.id, traveler_id=t["Cara"].id, role="companion"),
                       TripTraveler(trip_id=ta.id, traveler_id=ann_guest.id, role="companion"),
                       TripTraveler(trip_id=tb.id, traveler_id=t["Bob"].id, role="self"),
                       TripTraveler(trip_id=tb.id, traveler_id=bob_guest.id,
                                    role="companion")])
            s.commit()
            ids = {**{k: v.id for k, v in u.items()},
                   **{"t_" + k.lower(): v.id for k, v in t.items()},
                   "mum": ann_guest.id, "bobs_guest": bob_guest.id,
                   "trip_ann": ta.id, "trip_bob": tb.id}
        yield ids
        with SessionLocal() as s:
            _wipe(s)

    def H(uid):
        with SessionLocal() as s:
            return {"Authorization": f"Bearer {authn.issue_access_token(s.get(User, uid))}"}

    def _sees(uid):
        with SessionLocal() as s:
            return scope.visible_traveler_ids(s, s.get(User, uid))

    # ------------------------------------------------------------------ who sees whom
    def test_each_person_sees_only_their_own_people(w):
        ann = _sees(w["ann"])
        assert {w["t_ann"], w["t_cara"], w["mum"]} <= ann
        assert not {w["t_bob"], w["bobs_guest"], w["t_orphan"], w["t_dee"]} & ann
        cara = _sees(w["cara"])                  # travels on Ann's trip
        assert {w["t_cara"], w["t_ann"], w["mum"]} <= cara and w["bobs_guest"] not in cara
        dee = _sees(w["dee"])                    # an admin's pickers follow the rule
        assert w["t_dee"] in dee and not {w["mum"], w["bobs_guest"], w["t_orphan"]} & dee

    def test_the_roster_api_offers_and_adds_only_your_people(w):
        h = H(w["ann"])
        url = f"/api/v1/trips/{w['trip_ann']}/travelers"
        assert w["bobs_guest"] not in [a["id"] for a in client.get(url, headers=h).json()["available"]]
        assert client.post(url, headers=h, json={"traveler_id": w["bobs_guest"]}).status_code == 404
        # The same name as Bob's guest makes a new guest of Ann's.
        out = client.post(url, headers=h, json={"name": P + "Bob's Guest"}).json()
        mine = next(t for t in out["travelers"] if t["display_name"] == P + "Bob's Guest")
        assert mine["id"] != w["bobs_guest"]
        with SessionLocal() as s:
            assert s.get(TravelerIdentity, mine["id"]).owner_id == w["ann"]
        assert "traveller_scope" in client.get("/api/v1/auth/methods").json()["capabilities"]

    def test_review_offers_and_matches_only_the_owners_people(w):
        """Who flew lists Ann's people; a ticket naming Bob's guest matches no
        one; and picking Bob's guest by id is refused as unknown."""
        with SessionLocal() as s:
            it = TravelItem(item_type="flight", schema_version="1.4.0", owner_id=w["ann"],
                            source={"type": "gmail", "ref": "ts", "capture_context": {}},
                            extraction={"extractor": "llm", "confidence": 0.9, "payload": {
                                "item_type": "flight", "booking_status": "confirmed",
                                "travelers": [{"raw_name": P + "Bob's Guest"}],
                                "flight": {"flight_number": "1",
                                           "marketing_carrier": {"name": "T", "iata": "TA"},
                                           "departure": {"place": {"raw": "YYZ", "iata": "YYZ"},
                                                         "time": {"local": "2026-10-01T08:00",
                                                                  "precision": "datetime",
                                                                  "origin": "document"}},
                                           "arrival": {"place": {"raw": "GVA", "iata": "GVA"},
                                                       "time": {"local": "2026-10-01T20:00",
                                                                "precision": "datetime",
                                                                "origin": "document"}}}}},
                            resolution={"outcome": "resolved", "targets": []},
                            review={"required": False}, status={"extract": "ok", "resolve": "ok"})
            s.add(it); s.commit()
            iid = it.id
        h = H(w["ann"])
        d = client.get(f"/api/v1/review/{iid}", headers=h).json()
        offered = {int(p["id"]) for p in d["passengers"]}
        assert w["mum"] in offered and not {w["bobs_guest"], w["t_bob"]} & offered
        assert d["passenger_names_unmatched"] == [P + "Bob's Guest"]
        r = client.patch(f"/api/v1/review/{iid}", headers=h,
                         json={"passengers": [str(w["bobs_guest"])]})
        assert r.status_code == 400 and "unknown traveller" in r.text

    def test_two_people_can_each_have_a_guest_of_the_same_name(w):
        with SessionLocal() as s:
            s.add(TravelerIdentity(display_name=P + "Mum", owner_id=w["bob"]))
            s.commit()
            assert s.query(TravelerIdentity).filter_by(display_name=P + "Mum").count() == 2

    # ------------------------------------------------------------------ account deletion
    def test_a_leavers_guests_pass_on_or_go(w):
        """Ann's guest Mum is on Ann's trip, which goes with her, so Mum goes.
        A guest of Ann's on Bob's trip passes to Bob."""
        from app import account_purge
        with SessionLocal() as s:
            kept = TravelerIdentity(display_name=P + "Shared", owner_id=w["ann"])
            s.add(kept); s.flush()
            s.add(TripTraveler(trip_id=w["trip_bob"], traveler_id=kept.id, role="companion"))
            s.query(TripTraveler).filter_by(trip_id=w["trip_ann"]).delete()
            s.commit()
            account_purge._owned_travellers(s, w["ann"], account_purge.Result())
            s.commit()
            assert s.get(TravelerIdentity, w["mum"]) is None
            assert s.get(TravelerIdentity, kept.id).owner_id == w["bob"]

    # ------------------------------------------------------------------ migration 0062
    def test_migration_0062_backfills_owners_and_frees_names(tmp_path):
        import os
        import subprocess

        import sqlalchemy as sa
        db = tmp_path / "mig.db"
        env = {**os.environ, "TX_DATABASE_URL": f"sqlite:///{db}"}

        def alembic(*args):
            r = subprocess.run([sys.executable, "-m", "alembic", *args], cwd=ROOT, env=env,
                               capture_output=True, text=True)
            assert r.returncode == 0, r.stderr[-2000:]

        alembic("upgrade", "0061")
        eng = sa.create_engine(f"sqlite:///{db}")
        with eng.begin() as c:
            c.execute(sa.text("DROP INDEX IF EXISTS uq_traveler_identities_owner_name"))
            names = [r[1] for r in c.execute(sa.text("PRAGMA table_info(traveler_identities)"))]
            if "owner_id" in names:
                # A fresh baseline is built from today's models; make it look
                # like a pre-0062 table so the upgrade has work to do.
                c.execute(sa.text("DROP INDEX IF EXISTS ix_traveler_identities_owner_id"))
                c.execute(sa.text("ALTER TABLE traveler_identities DROP COLUMN owner_id"))
            for i, n in ((1, "Linked"), (2, "Guest"), (3, "Loose")):
                c.execute(sa.text("INSERT INTO traveler_identities (id, display_name, kind, "
                                  "generic) VALUES (:i, :n, 'guest', 0)"), {"i": i, "n": n})
            c.execute(sa.text("INSERT INTO users (id, username, auth_source, created_at, "
                              "traveler_id) VALUES ('u1', 'u1', 'local', '2026-10-01', 1)"))
            c.execute(sa.text("INSERT INTO trips (id, name, source, owner_id, created_at, "
                              "updated_at) VALUES ('t1', 'T', 'manual', 'u1', '2026-10-01', "
                              "'2026-10-01')"))
            c.execute(sa.text("INSERT INTO trip_travelers (trip_id, traveler_id, role) "
                              "VALUES ('t1', 2, 'companion')"))
        alembic("upgrade", "head")
        with eng.begin() as c:
            got = dict(c.execute(sa.text(
                "SELECT display_name, owner_id FROM traveler_identities")).fetchall())
            assert got == {"Linked": "u1", "Guest": "u1", "Loose": None}
            # A second "Guest" under another owner is allowed now.
            c.execute(sa.text("INSERT INTO traveler_identities (display_name, kind, generic, "
                              "owner_id) VALUES ('Guest', 'guest', 0, 'u2')"))
        alembic("downgrade", "0061")
