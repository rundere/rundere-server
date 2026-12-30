"""Importing an account's archive (SPEC-13 §7, D-275): everything comes over once,
nothing a file says reaches anyone else's rows, and what someone has stays theirs.

The account in it is tests/archive_world.py's, made on "another server": a second
database. Run: pytest tests/test_archive_import.py
"""
import copy
import hashlib
import io
import json
import os
import re
import sys
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    from fastapi.testclient import TestClient
    DEPS = True
except ImportError:
    DEPS = False

if DEPS:
    import archive_world
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app import (account_purge, archive, archive_import, archive_rows, authn, confirm, documents,
                     expenses, households, import_jobs, import_store, retention, server_identity)
    from app import models as m
    from app.archive_read import BadArchive
    from app.config import settings
    from app.db import SessionLocal, engine
    from app.main import app
    from app.trips.routes import discovery_values

    m.Base.metadata.create_all(engine)
    PW = "imx-correct-horse"
    THERE = "11111111-2222-4333-8444-555555555555"       # the other server
    OLD = Path(__file__).parent / "data" / "archive-5.2.1.zip"
    MAX = 100 * 1024 * 1024
    KINDS = (m.Trip, m.TripActivity, m.TripExpense, m.TripBudgetItem, m.JournalEntry, m.SavedPlace,
             m.PlaceList, m.Document, m.TravelItem, m.InventoryItem, m.PackingTemplate, m.Bag,
             m.TravelerIdentity, m.HomeProfile, m.DiscoveryProfile, m.PackingProfile, m.TripTraveler,
             m.TripRate, m.SavedPlaceFiling, m.PlaceListMember, m.DiscoveryFinding,
             m.DiscoveryItem, m.PackingPlan, m.PackingItem, m.TripExpenseShare, m.TripExpenseComment)

    @pytest.fixture(autouse=True)
    def env(tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "auth_required", True)
        monkeypatch.setattr(settings, "auth_cookie_secure", False)
        monkeypatch.setattr(settings, "export_dir", str(tmp_path / "exports"))
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / ".rundere-documents").touch()       # another test may leave rows
        monkeypatch.setattr(settings, "documents_dir", str(tmp_path / "docs"))
        monkeypatch.setattr(settings, "clamav_url", "http://scan.test")
        monkeypatch.setattr(documents, "_scan", lambda *a: None)
        monkeypatch.setattr(import_jobs._EXECUTOR, "submit", lambda fn, *a: fn(*a))
        confirm._attempts._hits.clear()
        yield tmp_path
        with SessionLocal() as s:
            uids = [i for (i,) in s.query(m.User.id).filter(m.User.username.like("imx-%"))]
        for uid in uids:
            with SessionLocal() as s:
                account_purge.purge(s, uid)
                s.commit()
        with SessionLocal() as s:
            s.query(m.TravelerIdentity).filter(m.TravelerIdentity.display_name.like("Imx %")).delete(
                synchronize_session=False)
            s.query(m.Household).filter(m.Household.name.like("Imx %")).delete(
                synchronize_session=False)
            s.commit()

    # ------------------------------------------------------------------ helpers
    @pytest.fixture(scope="module")
    def sent(tmp_path_factory):
        """The archive of `archive_world`'s account, made on the other server."""
        folder = tmp_path_factory.mktemp("there")
        there = create_engine(f"sqlite:///{folder}/there.db")
        m.Base.metadata.create_all(there)
        real, docs = server_identity.server_id, settings.documents_dir
        try:
            server_identity.server_id = lambda: THERE
            settings.documents_dir = str(folder / "docs")
            with sessionmaker(there, autoflush=False, expire_on_commit=False)() as s:
                name = archive_world.fill(s)
                user = s.query(m.User).filter_by(username=name).one()
                archive.build(s, user, folder / "a.zip")
                trip = s.query(m.Trip).filter_by(name="Lofoten by ferry").one()
                balance = expenses.summarize(s, trip, user)
                names = dict(s.query(m.TravelerIdentity.id, m.TravelerIdentity.display_name))
        finally:
            server_identity.server_id, settings.documents_dir = real, docs
            there.dispose()
        return {"zip": (folder / "a.zip").read_bytes(),
                "net": {names[t]: n for t, n in balance.net.items()}, "total": balance.total}

    def _user(name="ada", *, person=True, **kw):
        with SessionLocal() as s:
            t = m.TravelerIdentity(display_name=f"Imx {name.title()}")
            s.add(t)
            s.flush()
            u = m.User(username=f"imx-{name}", email=f"imx-{name}@example.test", auth_source="local",
                       password_hash=authn.hash_password(PW),
                       traveler_id=t.id if person else None, **kw)
            s.add(u)
            s.commit()
            s.expunge(u)
            return u

    def _web(user, sure=True):
        c = TestClient(app, follow_redirects=False)
        c.cookies.set(settings.auth_cookie_name, authn.issue_web_token(user))
        if sure:
            r = c.post("/account/confirm", data={"password": PW, "next": "/account/import"})
            assert r.status_code == 303 and r.headers["location"] == "/account/import"
        return c

    def _files(data):
        zf = zipfile.ZipFile(io.BytesIO(data))
        return {n: zf.read(n) for n in zf.namelist()}

    def _change(data, **kw):
        """The archive with its files changed, and checksums that say it's fine.
        `manifest`: fields of it. `edit`: {path or start of it: fn(document)}.
        `without`: fields the manifest doesn't have. `drop`: paths to leave out."""
        files = _files(data)
        manifest = json.loads(files.pop("manifest.json"))
        manifest.update(kw.get("manifest", {}))
        for key in kw.get("without", ()):
            del manifest[key]
        for start, fn in kw.get("edit", {}).items():
            for path in [p for p in files if p.startswith(start) and p.endswith(".json")]:
                doc = json.loads(files[path])
                fn(doc)
                files[path] = json.dumps(doc).encode()
        for path in kw.get("drop", ()):
            del files[path]
        manifest["files"] = [f for f in manifest["files"] if f["path"] in files]
        for f in manifest["files"]:
            f["sha256"] = hashlib.sha256(files[f["path"]]).hexdigest()
            f["bytes"] = len(files[f["path"]])
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
            for path, body in {**files, "manifest.json": json.dumps(manifest)}.items():
                zf.writestr(path, body)
        return out.getvalue()

    def _lofoten(fn):
        """An edit for the full trip alone."""
        return {"trips/": lambda d: fn(d) if d["name"] == "Lofoten by ferry" else None}

    def _upload(c, data):
        return c.post("/account/import", files={"file": ("a.zip", data, "application/zip")})

    def _offer(c, data):
        """Upload; the preview's address, its text and what its form would send."""
        r = _upload(c, data)
        assert r.status_code == 303, re.sub(r"<[^>]+>", " ", r.text)[-600:]
        at = r.headers["location"]
        page = c.get(at)
        assert page.status_code == 200
        form = {}
        for tag in re.findall(r"<input[^>]+>", page.text):
            name, value = re.search(r'name="([^"]+)"', tag), re.search(r'value="([^"]*)"', tag)
            if name and (" checked" in tag or 'type="hidden"' in tag):
                form[name[1]] = value[1]
        return at, page.text, form

    def _import(user, data, c=None, *, drop=(), **ticked):
        """Import with the preview's own defaults, and `ticked` on top. The state."""
        c = c or _web(user)
        at, _, form = _offer(c, data)
        form.update({k.replace("_", "-"): v for k, v in ticked.items()})
        r = c.post(at, data={k: v for k, v in form.items() if k not in drop})
        assert r.status_code == 303 and r.headers["location"] == "/account/import", r.text[:500]
        doc = import_jobs.state(user.id)
        assert c.get("/account/import").status_code == 200
        return doc

    def _export(user, tmp_path) -> dict:
        with SessionLocal() as s:
            archive.build(s, s.get(m.User, user.id), tmp_path / "again.zip")
        return (tmp_path / "again.zip").read_bytes()

    def _counts():
        with SessionLocal() as s:
            return {k.__tablename__: s.query(k).count() for k in KINDS}

    def _trip(user, name="Lofoten by ferry"):
        with SessionLocal() as s:
            return s.query(m.Trip).filter_by(owner_id=user.id, name=name).one_or_none()

    def _delete_trip(c, trip_id):
        r = c.post(f"/trips/{trip_id}/delete")
        assert r.status_code in (200, 303), r.status_code

    # ------------------------------------------------------------------ §7.8: there and back
    def _unmoved(value):
        """Without where each row came from, which is what an import adds."""
        if isinstance(value, dict):
            return {k: _unmoved(v) for k, v in value.items() if k != "origins"}
        return [_unmoved(v) for v in value] if isinstance(value, list) else value

    def _plain(data) -> dict:
        """An archive with what must differ taken out: ids and import dates."""
        uuid4 = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
        out = {}
        for path, body in _files(data).items():
            if not path.endswith(".json") or path in ("manifest.json", "profile/account.json"):
                continue
            doc = json.loads(body)
            if path.startswith("trips/"):
                if doc["shared_with_me"]:
                    continue                             # §7.3: not recreated
                path = f"trips/{doc['name']}"
                for item in doc["timeline"]:
                    if item["geo"]:                      # made again from the same values
                        del item["geo"]["at"], item["geo"]["key"]
                doc["timeline"].sort(key=lambda a: json.dumps(a["values"], sort_keys=True))
                for key in ("expenses", "planned_costs"):
                    doc[key].sort(key=lambda e: (e["title"] or "", e["amount"]))
                    for e in doc[key]:
                        if "shares" in e:
                            e["shares"].sort(key=lambda x: x["traveller"])
                doc["travellers"].sort(key=lambda p: p["ref"])
            if path == "documents/index.json":           # a deleted file is only a name
                doc["documents"] = [d for d in doc["documents"] if d["path"]]
                for d in doc["documents"]:
                    assert d.pop("source") in ("upload", "import")
            if path == "journal.json":
                for e in doc["entries"]:
                    e["trip_id"] = None if e["body"] == "Cake for Ines" else e["trip_id"]
            for homes in [doc.get("homes")] + [p["homes"] for p in doc.get("people", ())]:
                (homes or []).sort(key=lambda h: h["label"])         # the databases differ
            if path == "places.json":
                doc["places"].sort(key=lambda p: p["place_key"])
                for p in doc["places"]:                  # worked out offline from the pin
                    for key in ("locality", "region", "country_code", "locality_source"):
                        del p[key]
            doc = _unmoved(doc)
            text = uuid4.sub("ID", json.dumps(doc, sort_keys=True))
            out[path] = json.loads(re.sub(r'"(person|ref|payer|traveller)": "\w+"', r'"\1": "P"', text))
        return out

    def test_there_and_back_changes_only_ids_and_dates_of_import(env, sent):
        ada = _user()
        with SessionLocal() as s:                        # the same name, so nothing else differs
            s.get(m.TravelerIdentity, ada.traveler_id).display_name = "Imx Rowan"
            s.commit()
        data = _change(sent["zip"], edit={
            "profile/traveller.json": lambda d: d["traveller"].update(name="Imx Rowan"),
            "trips/": lambda d: [p.update(name="Imx Rowan") for p in d["travellers"] if p["is_me"]]})
        doc = _import(ada, data, again="1", value_look="archive")
        assert doc["status"] == "done" and not doc["failed"]
        first, second = _plain(data), _plain(_export(ada, env))
        assert first.keys() == second.keys()
        for path in first:
            if path.startswith("trips/"):                # a new member hasn't answered
                assert first[path].pop("my_preferences") in (None, {"answer": None,
                                                                    "answered_at": None})
                second[path].pop("my_preferences")
            assert first[path] == second[path], path
        with SessionLocal() as s:
            assert s.get(m.User, ada.id).ui_theme == "random"

    def test_balances_and_totals_are_the_same_to_the_cent(sent):
        ada = _user()
        _import(ada, sent["zip"])
        with SessionLocal() as s:
            trip = s.merge(_trip(ada))
            got = expenses.summarize(s, trip, s.get(m.User, ada.id))
            names = dict(s.query(m.TravelerIdentity.id, m.TravelerIdentity.display_name))
            net = {names[t].replace("Imx Ada", "Rowan Vale"): n for t, n in got.net.items()}
            assert net == sent["net"] and got.total == sent["total"]
            assert {(e.currency, e.amount) for e in s.query(m.TripExpense).filter_by(
                trip_id=trip.id, kind="expense")} == {("NOK", "100.01"), ("JPY", "2750"),
                                                      ("TND", "12.345")}
        counts = import_jobs.state(ada.id)["counts"]
        assert counts["totals"] == [["JPY", "2750", "2750"], ["NOK", "100.01", "100.01"],
                                    ["TND", "12.345", "12.345"]]
        assert all(there == here for _, there, here in counts["rows"]), counts["rows"]
        assert [t["name"] for t in counts["shared"]] == ["Ines's birthday"]

    # ------------------------------------------------------------------ §7.4: again
    def test_the_same_archive_twice_adds_nothing_even_after_edits(sent):
        ada = _user()
        c = _web(ada)
        _import(ada, sent["zip"], c)
        with SessionLocal() as s:
            trip = s.query(m.Trip).filter_by(owner_id=ada.id, name="Lofoten by ferry").one()
            trip.name, trip.notes = "Renamed here", None
            s.query(m.JournalEntry).filter_by(owner_id=ada.id).first().body = "Edited here"
            s.query(m.SavedPlace).filter_by(owner_id=ada.id, name="Kelp House").one().notes = "Mine"
            s.query(m.TravelerIdentity).filter_by(owner_id=ada.id, display_name="Otis Brandt"
                                                  ).one().notes = "Mine"
            s.commit()
        before = _counts()
        _import(ada, sent["zip"], c, again="1")
        assert _counts() == before
        with SessionLocal() as s:
            assert s.query(m.Trip).filter_by(owner_id=ada.id, name="Renamed here").one().notes is None
            assert s.query(m.JournalEntry).filter_by(owner_id=ada.id, body="Edited here").count() == 1
            assert s.query(m.SavedPlace).filter_by(owner_id=ada.id, notes="Mine").count() == 1

    def test_what_they_deleted_stays_deleted_unless_they_ask(sent):
        ada = _user()
        c = _web(ada)
        _import(ada, sent["zip"], c)
        _delete_trip(c, _trip(ada).id)
        with SessionLocal() as s:
            s.query(m.JournalEntry).filter_by(owner_id=ada.id, body="Cake for Ines").delete()
            s.query(m.InventoryItem).filter_by(user_id=ada.id).delete()
            s.commit()
        at, page, form = _offer(c, sent["zip"])
        assert "It was here and isn't any more" in page and "here before and" in page
        assert "trip-0" not in form and "again" not in form
        _import(ada, sent["zip"], c)
        assert _trip(ada) is None
        with SessionLocal() as s:
            assert not s.query(m.JournalEntry).filter_by(owner_id=ada.id, body="Cake for Ines").count()
            assert not s.query(m.InventoryItem).filter_by(user_id=ada.id).count()
        lofoten = next(i for i, t in enumerate(import_store.notes(
            import_store.find(ada.id, "account", _offer(c, sent["zip"])[0].rsplit("/", 1)[1]))["trips"])
            if t["name"] == "Lofoten by ferry")
        _import(ada, sent["zip"], c, again="1", **{f"trip_{lofoten}": "1"})
        trip = _trip(ada)
        with SessionLocal() as s:
            assert s.query(m.JournalEntry).filter_by(owner_id=ada.id, body="Cake for Ines").count() == 1
            assert s.query(m.InventoryItem).filter_by(user_id=ada.id).count() == 1
            # What had stayed behind without its trip is on it again.
            assert s.query(m.JournalEntry).filter_by(
                owner_id=ada.id, body="Rain, then *light*").one().trip_id == trip.id
        before = _counts()
        _import(ada, sent["zip"], c, again="1")
        assert _counts() == before

    def test_their_own_archive_back_into_the_same_account_doubles_nothing(env, sent):
        ada = _user()
        c = _web(ada)
        _import(ada, sent["zip"], c)
        own = _export(ada, env)
        before = _counts()
        at, page, form = _offer(c, own)
        assert "Already here" in page and not [k for k in form if k.startswith("trip-")]
        _import(ada, own, c, again="1")
        assert _counts() == before
        _delete_trip(c, _trip(ada).id)
        _import(ada, own, c)
        assert _trip(ada) is None                        # they deleted it, so it isn't "missing"

    def test_an_archive_from_5_2_1_comes_over_whole_and_only_once():
        ada = _user()
        c = _web(ada)
        doc = _import(ada, OLD.read_bytes(), c)
        assert doc["status"] == "done" and not doc["failed"], doc
        # Before 5.3 an archive held no people of its own and no captures.
        assert {label for label, there, here in doc["counts"]["rows"] if there != here} == set()
        with SessionLocal() as s:
            trip = s.merge(_trip(ada))
            assert s.query(m.TripTraveler).filter_by(trip_id=trip.id).count() == 3
            people = s.query(m.TravelerIdentity).filter_by(owner_id=ada.id).all()
            assert {p.display_name for p in people} == {"Wren Vale", "Otis Brandt"}
            assert s.query(m.TripExpense).filter_by(trip_id=trip.id).count() == 4
        before = _counts()
        _import(ada, OLD.read_bytes(), c, again="1")
        assert _counts() == before

    def test_a_trip_that_came_as_a_trip_file_is_the_same_trip(sent):
        """`origins` is shared with D-276."""
        ada = _user()
        path = next(p for p, b in _files(sent["zip"]).items()
                    if p.startswith("trips/") and json.loads(b)["name"] == "Lofoten by ferry")
        with SessionLocal() as s:
            trip = m.Trip(name="Came as a file", owner_id=ada.id)
            s.add(trip)
            s.flush()
            s.add(m.Origin(user_id=ada.id, via="import", server_id=THERE, kind="trip",
                           origin_id=path[6:-5], local_id=trip.id))
            s.commit()
        _import(ada, sent["zip"])
        assert _trip(ada) is None

    # ------------------------------------------------------------------ and back again (D-295)
    HOSTED, THIRD = (f"{n * 8}-2222-4333-8444-555555555555" for n in "23")

    @pytest.fixture
    def at(monkeypatch):
        """Be on another server. Each has its own person in the same database, so a
        look at anyone else's rows would find them."""
        return lambda server: monkeypatch.setattr(server_identity, "server_id", lambda: server)

    def _native(user):
        """As if they had always been here: nothing says where it came from."""
        with SessionLocal() as s:
            s.query(m.Origin).filter_by(user_id=user.id).delete()
            s.commit()

    def _same_counts(doc):
        assert doc["status"] == "done" and not doc["failed"], doc
        assert doc["counts"]["rows"][0][2] and doc["counts"]["totals"]
        # A trip others share isn't recreated, so it isn't in these.
        assert {(label, there, here) for label, there, here in doc["counts"]["rows"]
                if there != here} == set()
        assert all(there == here for _, there, here in doc["counts"]["totals"])

    def _at_home(sent, at):
        """Ada, whose account has always been on THERE. Its rows come from an
        archive only because that is the quickest way to make them."""
        at(HOSTED)
        ada = _user()
        _import(ada, sent["zip"])
        _native(ada)
        at(THERE)
        assert _trip(ada) is not None
        return ada

    def _purge(user):
        with SessionLocal() as s:
            account_purge.purge(s, user.id)
            s.commit()

    def _sql(fn):
        with SessionLocal() as s:
            out = fn(s)
            s.commit()
            return out

    def _hop(at, env, source, server, user, **ticked):
        """`source`'s archive into `user`'s account on `server`."""
        data = _leave(at, env, source)
        at(server)
        return _import(user, data, **ticked)

    def _leave(at, env, user):
        """Their archive, made on the server they are on."""
        at({"imx-ada": THERE, "imx-bea": HOSTED, "imx-cy": THIRD}[user.username])
        return _export(user, env)

    def test_home_hosted_home_doubles_nothing_and_the_counts_match(env, sent, at):
        ada = _at_home(sent, at)
        bea, cy = _user("bea"), _user("cy")
        _same_counts(_hop(at, env, ada, HOSTED, bea))
        before = _counts()
        _same_counts(_hop(at, env, bea, THERE, ada))
        assert _counts() == before
        _same_counts(_hop(at, env, bea, THERE, ada, again="1"))
        assert _counts() == before
        # One more server in between, which never heard of the first.
        _same_counts(_hop(at, env, bea, THIRD, cy))
        before = _counts()
        _same_counts(_hop(at, env, cy, THERE, ada))
        _same_counts(_hop(at, env, cy, HOSTED, bea))
        assert _counts() == before

    def test_what_was_new_there_comes_home_with_its_people(env, sent, at):
        ada = _at_home(sent, at)
        bea = _user("bea")
        _hop(at, env, ada, HOSTED, bea)

        def new(s):
            wren = s.query(m.TravelerIdentity).filter_by(owner_id=bea.id, display_name="Wren Vale").one()
            wren.display_name = "Wren V."                # another name there, the same person
            trip = m.Trip(name="Imx new there", owner_id=bea.id)
            s.add(trip)
            s.flush()
            s.add(m.TripTraveler(trip_id=trip.id, traveler_id=wren.id))
            s.add(m.JournalEntry(owner_id=bea.id, entry_date="2031-01-01", body="Written there",
                                 captured_at=datetime.now(timezone.utc), trip_id=trip.id))
        _sql(new)
        people = _counts()["traveler_identities"]
        _hop(at, env, bea, THERE, ada)
        assert _counts()["traveler_identities"] == people
        trip = _trip(ada, "Imx new there")
        with SessionLocal() as s:
            assert s.query(m.JournalEntry).filter_by(owner_id=ada.id, trip_id=trip.id).count() == 1
            assert [n for (n,) in s.query(m.TravelerIdentity.display_name).join(
                m.TripTraveler, m.TripTraveler.traveler_id == m.TravelerIdentity.id).filter(
                m.TripTraveler.trip_id == trip.id)] == ["Wren Vale"]

    def test_what_changed_there_is_said_and_comes_only_as_a_second_copy(env, sent, at):
        ada = _at_home(sent, at)
        bea = _user("bea")
        _hop(at, env, ada, HOSTED, bea)

        def change(s):
            trip = s.query(m.Trip).filter_by(owner_id=bea.id, name="Lofoten by ferry").one()
            trip.name = "Lofoten by bus"
            s.add(m.TripActivity(trip_id=trip.id, type="note", values={"title": "New there"}))
            entry = s.query(m.JournalEntry).filter_by(owner_id=bea.id, trip_id=trip.id).first()
            entry.body = "Rewritten there"
        _sql(change)
        data, before, mine = _leave(at, env, bea), _counts(), _trip(ada)
        at(THERE)
        c = _web(ada)
        _, page, form = _offer(c, data)
        assert f'<a href="/trips/{mine.id}">Lofoten by ferry</a>' in page
        assert "“Lofoten by bus” in the archive" in page and "1 of them reads differently here" in page
        assert not [k for k in form if k.startswith("copy-") or k == "journal-copies"]
        _import(ada, data, c)
        assert _counts() == before

        n = re.search(r'“Lofoten by bus”.*?name="copy-(\d+)"', page, re.S)[1]
        ticked = {f"copy_{n}": "1", "journal_copies": "1"}
        doc = _import(ada, data, c, **ticked)
        _same_counts(doc)
        second = _trip(ada, "Lofoten by bus (second copy)")
        assert second is not None and _trip(ada).id == mine.id
        with SessionLocal() as s:
            assert s.query(m.TripActivity).filter_by(trip_id=second.id, type="note").filter(
                m.TripActivity.values["title"].as_string() == "New there").count() == 1
            copy = s.query(m.JournalEntry).filter_by(owner_id=ada.id, body="Rewritten there").one()
            first = s.get(m.JournalEntry, copy.duplicated_from)
            assert first.owner_id == ada.id and first.trip_id == copy.trip_id == mine.id
        after = _counts()
        _, page, _ = _offer(c, data)
        assert "the second copy</a> you brought over" in page and "reads differently" not in page
        _import(ada, data, c, **ticked)                  # a made-up tick, or a restart
        assert _counts() == after
        # From here on it is a trip like any other: it goes along as its own.
        _hop(at, env, ada, HOSTED, bea)
        assert _trip(bea, "Lofoten by bus (second copy)") is not None

    def test_what_they_deleted_at_home_stays_deleted_when_it_comes_back(env, sent, at):
        ada = _at_home(sent, at)
        bea = _user("bea")
        _hop(at, env, ada, HOSTED, bea)
        _delete_trip(_web(ada), _trip(ada).id)

        def forget(s):
            s.query(m.TravelerIdentity).filter_by(owner_id=ada.id, display_name="Wren Vale").delete()
        _sql(forget)
        people = _counts()["traveler_identities"]
        _hop(at, env, bea, THERE, ada)
        assert _trip(ada) is None and _counts()["traveler_identities"] == people

    def test_a_new_account_at_home_gets_it_all_back(env, sent, at):
        """They deleted the old one there, as the guide says. The new one never had
        these trips, so nothing of them is "deleted here"."""
        ada = _at_home(sent, at)
        bea = _user("bea")
        _hop(at, env, ada, HOSTED, bea)
        _purge(ada)
        new = _user("new", created_at=datetime(2032, 1, 1, tzinfo=timezone.utc))
        _same_counts(_hop(at, env, bea, THERE, new))
        with SessionLocal() as s:
            assert s.query(m.TravelerIdentity).filter_by(owner_id=new.id, display_name="Wren Vale").count()

    def test_an_archive_from_5_2_1_goes_on_and_comes_back_home(env, sent, at):
        """Its rows say "" for the server they were on."""
        ada = _at_home(sent, at)
        old = _change(_export(ada, env), without=["server_id"])
        bea, cy = _user("bea"), _user("cy")
        at(HOSTED)
        _same_counts(_import(bea, old))
        before = _counts()
        _same_counts(_hop(at, env, bea, THERE, ada))
        assert _counts() == before
        # The same from the archive 5.2.1 itself wrote, on to a third server and back.
        _purge(bea)
        bea = _user("bea")
        at(HOSTED)
        _import(bea, OLD.read_bytes())
        _same_counts(_hop(at, env, bea, THIRD, cy))
        before = _counts()
        _same_counts(_hop(at, env, cy, HOSTED, bea))
        at(THIRD)
        _import(cy, OLD.read_bytes())
        assert _counts() == before

    def test_a_forged_past_reaches_nobody_else_and_only_hides_their_own(env, sent, at):
        ada = _at_home(sent, at)
        eve = _user("eve")
        with SessionLocal() as s:
            own = m.Trip(name="Imx Eve's own", owner_id=eve.id)
            s.add(own)
            s.commit()
            own_id = own.id
        hers = _trip(ada)

        def past(origins):
            def edit(d):
                if d["name"] == "Lofoten by ferry":
                    d["origins"] = [{"server_id": sid, "id": i} for sid, i in origins]
            return _change(sent["zip"], manifest={"server_id": HOSTED}, edit={"trips/": edit})
        c = _web(eve)
        # Someone else's id gets the answer an id of nobody's gets.
        pages = [_offer(c, past([(THERE, i)]))[1] for i in (hers.id, "0" * 8 + hers.id[8:])]
        plain = [re.sub(r'/account/import/[\w-]+|value="[0-9a-f]{64}"', "", p) for p in pages]
        assert plain[0] == plain[1] and hers.id not in pages[0]
        # Her own is only "already here", by its name, and nothing is written to it.
        _, page, _ = _offer(c, past([(THERE, own_id), (HOSTED, "x"), ("bad id!", "\n"), ("", "")]))
        assert "Imx Eve&#39;s own</a>" in page
        _import(eve, past([(THERE, own_id)]), c)
        assert _trip(eve) is None and _trip(eve, "Imx Eve's own").id == own_id
        with SessionLocal() as s:
            assert s.query(m.TripActivity).filter_by(trip_id=own_id).count() == 0
            assert s.get(m.Trip, hers.id).owner_id == ada.id

    def test_two_trips_that_claim_one_past_both_come_once(sent, at):
        at(THERE)
        ada = _user()

        def same(d):
            d["origins"] = [{"server_id": THIRD, "id": "one"}] * 2
            for a in d["timeline"]:
                a["origins"] = [{"server_id": THIRD, "id": "item"}]
        data = _change(sent["zip"], manifest={"server_id": HOSTED}, edit={"trips/": same})
        doc = _import(ada, data)
        assert doc["status"] == "done" and not doc["failed"]
        trips = _counts()["trips"]
        assert next(r for r in doc["counts"]["rows"] if r[0] == "Trips you own")[1] == len(doc["trips"])
        _import(ada, data)
        assert _counts()["trips"] == trips

    def test_a_past_that_is_too_long_is_refused(sent):
        ada = _user()
        many = [{"server_id": THIRD, "id": str(n)} for n in range(51)]
        r = _upload(_web(ada), _change(sent["zip"], edit=_lofoten(lambda d: d.update(origins=many))))
        assert r.status_code == 400

    def test_the_preview_says_when_a_same_name_becomes_another_person(env, sent, at):
        def twins(d):
            d["people"].append({**copy.deepcopy(d["people"][0]), "person": "p99", "nationality": "SE"})
        data = _change(sent["zip"], edit={"people.json": twins})
        ada = _user()
        c = _web(ada)
        with SessionLocal() as s:
            s.add(m.TravelerIdentity(display_name="Wren Vale", owner_id=ada.id, kind="guest"))
            s.commit()
        _, page, _ = _offer(c, sent["zip"])
        assert "If you don't tick this, <b>another person</b> of this name is added." in page
        _import(ada, data, c)
        _delete_trip(c, _trip(ada).id)
        _, page, form = _offer(c, data)
        assert "a trip you bring over that names them adds <b>another person</b>" in page
        assert not [k for k in form if k.startswith("same-")]

    def test_someone_they_only_have_there_is_told_apart_from_a_namesake(env, sent, at):
        ada = _at_home(sent, at)
        bea = _user("bea")
        _sql(lambda s: s.add(m.TravelerIdentity(display_name="Wren Vale", owner_id=bea.id,
                                                kind="guest", generic=False)))
        _hop(at, env, ada, HOSTED, bea)
        people, data = _counts()["traveler_identities"], _leave(at, env, bea)
        at(THERE)
        c = _web(ada)
        _, page, form = _offer(c, data)
        assert "The same person as Wren Vale in my people" in page
        assert "You already have someone else of this name. <b>Another person</b>" in page
        _import(ada, data, c)
        _import(ada, data, c)
        assert _counts()["traveler_identities"] == people + 1

    # ------------------------------------------------------------------ someone else's rows
    def test_an_archive_that_claims_someone_elses_ids_reaches_none_of_them(env, sent):
        """The server id and every id in a file are claims. Ben alters his own copy
        of Ada's archive; nothing of hers changes or shows, and an id that is hers
        gets the same answer as one nobody has."""
        ada, ben = _user("ada"), _user("ben")
        _import(ada, sent["zip"])
        hers = _export(ada, env)
        with SessionLocal() as s:
            trip = s.merge(_trip(ada))
            was = (trip.name, trip.updated_at, trip.owner_id)
            journal = [(e.id, e.body, e.trip_id, e.owner_id) for e in
                       s.query(m.JournalEntry).filter_by(owner_id=ada.id).order_by(m.JournalEntry.id)]
        c = _web(ben)
        _, page, form = _offer(c, hers)
        # Every trip in it, hers or invented, is "deleted here": this server's id, not his row.
        assert page.count("It was here and isn't any more") == 2 and "Already here" not in page
        assert "/trips/" + trip.id not in page
        _import(ben, hers, c, again="1", trip_0="1", trip_1="1")
        mine = _trip(ben)
        assert mine.id != trip.id and mine.owner_id == ben.id
        with SessionLocal() as s:
            now = s.get(m.Trip, trip.id)
            assert (now.name, now.updated_at, now.owner_id) == was
            assert journal == [(e.id, e.body, e.trip_id, e.owner_id) for e in s.query(
                m.JournalEntry).filter_by(owner_id=ada.id).order_by(m.JournalEntry.id)]
            # Ada isn't on Ben's copy, and Ben isn't on hers.
            assert not s.query(m.TripTraveler).filter_by(
                trip_id=mine.id, traveler_id=ada.traveler_id).count()
            assert not s.query(m.TripTraveler).filter_by(
                trip_id=trip.id, traveler_id=ben.traveler_id).count()
        assert c.get(f"/trips/{trip.id}").status_code == 404
        assert _web(ada).get(f"/trips/{mine.id}").status_code == 404

    def test_an_import_gives_no_right_to_anything(sent):
        """No account, admin, household, share, link, token or address (§7.7)."""
        ada = _user()
        tables = [m.User, m.TripMember, m.Household, m.PersonalApiToken, m.ApiKey, m.UserIntegration,
                  m.InboxAddress, m.OAuthGrant]
        with SessionLocal() as s:
            before = [s.query(t).count() for t in tables]
        data = _change(sent["zip"], edit={"profile/account.json": lambda d: d.update(
            is_admin=True, username="root", household={"name": "Imx Home", "role": "manager",
                                                       "managed": True})
            if "is_admin" in d else None})
        _import(ada, data)
        with SessionLocal() as s:
            assert [s.query(t).count() for t in tables] == before
            user = s.get(m.User, ada.id)
            assert (user.is_admin, user.username, user.email) == (
                False, "imx-ada", "imx-ada@example.test")
            owned = [t.id for t in s.query(m.Trip).filter_by(owner_id=ada.id)]
            on = {t for (t,) in s.query(m.TripTraveler.traveler_id).filter(
                m.TripTraveler.trip_id.in_(owned))}
            logins = {t for (t,) in s.query(m.User.traveler_id).filter(m.User.traveler_id.isnot(None))}
            assert on & logins == {ada.traveler_id}

    def test_a_name_that_is_someones_with_a_login_stays_a_name(sent):
        ada, otis = _user("ada"), _user("otis")
        with SessionLocal() as s:                        # an account called like the archive's guest
            s.get(m.TravelerIdentity, otis.traveler_id).display_name = "Imx Otis"
            s.commit()
        data = _change(sent["zip"], edit={"trips/": lambda d: [
            p.update(name="Imx Otis") for p in d["travellers"] if p["name"] == "Otis Brandt"]})
        c = _web(ada)
        _, page, form = _offer(c, data)
        assert "in my people" not in page
        _import(ada, data, c, same_0="1", same_1="1")
        assert _web(otis).get(f"/trips/{_trip(ada).id}").status_code == 404

    def test_the_file_someone_else_has_too_says_nothing(sent):
        ada, ben = _user("ada"), _user("ben")
        for user in (ada, ben):
            doc = _import(user, sent["zip"])
            assert doc["did"]["document"] == {"removed": 1, "added": 1}
        with SessionLocal() as s:
            rows = s.query(m.Document).filter(m.Document.owner_id.in_([ada.id, ben.id])).all()
            assert len(rows) == 2 and len({documents.path_for(d) for d in rows}) == 2

    # ------------------------------------------------------------------ people
    def test_people_are_matched_only_when_ticked_and_only_filled_in(sent):
        ada = _user()
        with SessionLocal() as s:
            s.add(m.TravelerIdentity(display_name="Wren Vale", owner_id=ada.id, kind="guest",
                                     nationality="SE"))
            s.commit()
        c = _web(ada)
        _, page, form = _offer(c, sent["zip"])
        n = re.search(r'name="same-(\d+)"', page)[1]
        assert f"same-{n}" not in form                   # asked, never assumed
        _import(ada, sent["zip"], c, **{f"same_{n}": "1"})
        with SessionLocal() as s:
            wren = s.query(m.TravelerIdentity).filter_by(owner_id=ada.id,
                                                         display_name="Wren Vale").one()
            assert wren.nationality == "SE" and wren.aliases == ["VALE/WREN MISS"]
            assert s.query(m.DiscoveryProfile).filter_by(traveler_id=wren.id).one().values[
                "food"]["allergies"] == "nuts"
            assert s.query(m.TripTraveler).filter_by(traveler_id=wren.id).count() == 1

    def test_without_the_tick_a_same_name_is_someone_else(sent):
        ada = _user()
        with SessionLocal() as s:
            s.add(m.TravelerIdentity(display_name="Wren Vale", owner_id=ada.id, kind="guest"))
            s.commit()
        _import(ada, sent["zip"])
        with SessionLocal() as s:
            assert {t for (t,) in s.query(m.TravelerIdentity.display_name).filter_by(
                owner_id=ada.id)} == {"Wren Vale", "Wren Vale (2)", "Otis Brandt"}
            assert not s.query(m.HomeProfile).join(
                m.TravelerIdentity, m.TravelerIdentity.id == m.HomeProfile.traveler_id).filter(
                m.TravelerIdentity.owner_id == ada.id,
                m.TravelerIdentity.display_name == "Wren Vale").count()

    def test_two_people_of_one_name_come_once_and_stay_two(sent):
        def twins(d):
            d["people"].append({**copy.deepcopy(d["people"][0]), "person": "p99", "nationality": "SE"})
        data = _change(sent["zip"], edit={"people.json": twins})
        ada = _user()
        c = _web(ada)
        _import(ada, data, c)
        before = _counts()
        with SessionLocal() as s:
            assert s.query(m.TravelerIdentity).filter(
                m.TravelerIdentity.owner_id == ada.id,
                m.TravelerIdentity.display_name.like("Wren Vale%")).count() == 2
        _import(ada, data, c)
        _import(ada, data, c, again="1")
        assert _counts() == before

    def test_an_account_waiting_to_be_deleted_cannot_import(sent):
        ada = _user()
        c = _web(ada)
        at, _, form = _offer(c, sent["zip"])
        with SessionLocal() as s:
            s.get(m.User, ada.id).deletion_due_at = datetime.now(timezone.utc) + timedelta(days=7)
            s.commit()
        for r in (c.get("/account/import"), _upload(c, sent["zip"]), c.get(at), c.post(at, data=form)):
            assert r.status_code == 303 and r.headers["location"].startswith("/account/delete")
        assert _trip(ada) is None

    def test_the_standard_look_they_chose_is_kept(sent):
        ada = _user()
        with SessionLocal() as s:
            s.get(m.User, ada.id).ui_theme = "base"
            s.commit()
        _import(ada, sent["zip"])
        with SessionLocal() as s:
            assert s.get(m.User, ada.id).ui_theme == "base"

    def _in_household(d):
        for p in d["people"]:
            p["in_household"] = True

    def test_only_a_manager_who_asks_brings_someone_into_the_household(sent):
        data = _change(sent["zip"], edit={"people.json": _in_household})
        ada, ben = _user("ada"), _user("ben")
        with SessionLocal() as s:
            households.create(s, s.get(m.User, ada.id), "Imx Kelp")
        c = _web(ada)
        _, page, form = _offer(c, data)
        n = re.search(r'name="household-(\d+)"', page)[1]
        assert f"household-{n}" not in form
        assert "household-" not in _offer(_web(ben), data)[1]        # he manages none
        _import(ben, data, **{f"household_{n}": "1"})                # and can't make it up
        _import(ada, data, c, **{f"household_{n}": "1"})
        with SessionLocal() as s:
            def home(user):
                return s.query(m.TravelerIdentity).filter_by(
                    owner_id=user.id, display_name="Wren Vale").one().household_id
            assert home(ada) is not None and home(ben) is None

    @pytest.mark.parametrize("started, carried_on, word", [
        (True, False, "step"), (False, False, None), (False, True, "paused")])
    def test_who_it_brings_in_is_as_sure_as_the_session_that_started_it(
            sent, monkeypatch, started, carried_on, word):
        """SPEC-17 §3.2: it runs later and without the session, and may be carried on, here
        by the person once they have a step."""
        data = _change(sent["zip"], edit={"people.json": _in_household})
        ada = _user("ada")
        c = _web(ada)
        with SessionLocal() as s:
            households.create(s, s.get(m.User, ada.id), "Imx Kelp")

        def with_a_step():
            with SessionLocal() as s:
                s.add(m.UserMfa(user_id=ada.id, confirmed_at=datetime.now(timezone.utc),
                                proven=True))
                s.commit()
            c.cookies.set(settings.auth_cookie_name, authn.issue_web_token(ada, mfa=True))
        if started:
            with_a_step()
        at, page, form = _offer(c, data)
        form[f"household-{re.search(r'name="household-(\d+)"', page)[1]}"] = "1"
        if carried_on:
            real = archive_import.Import._people
            monkeypatch.setattr(archive_import.Import, "_people", lambda self: 1 / 0)
        assert c.post(at, data=form).status_code == 303
        if carried_on:
            assert import_jobs.state(ada.id)["status"] == "stopped"
            monkeypatch.setattr(archive_import.Import, "_people", real)
            with_a_step()
            assert c.post("/account/import/carry-on").status_code == 303
        assert import_jobs.state(ada.id)["status"] == "done"
        with SessionLocal() as s:
            wren = s.query(m.TravelerIdentity).filter_by(owner_id=ada.id,
                                                         display_name="Wren Vale").one()
            assert wren.household_id and wren.brought_by == ada.id and wren.brought_at
            assert wren.brought_with == word

    def test_someone_in_doubt_is_neither_read_nor_filled_in(sent):
        """Ada keeps a household whose Wren was brought in by an account with a step."""
        ada, eve = _user("ada"), _user("eve")
        with SessionLocal() as s:
            households.create(s, s.get(m.User, ada.id), "Imx Kelp")
            home = s.get(m.HouseholdMember, ada.id).household_id
            s.add(m.TravelerIdentity(display_name="Wren Vale", owner_id=ada.id, kind="guest",
                                     household_id=home, notes="kept-from-ada", brought_by=eve.id,
                                     brought_with="paused"))
            s.commit()
        c = _web(ada)
        at, page, form = _offer(c, sent["zip"])
        assert "kept-from-ada" not in page
        for n in re.findall(r'name="same-(\d+)"', page):
            form[f"same-{n}"] = "1"
        assert c.post(at, data=form).status_code == 303
        with SessionLocal() as s:
            wren = s.query(m.TravelerIdentity).filter_by(brought_by=eve.id).one()
            assert not wren.aliases and wren.nationality is None
            for model in (m.HomeProfile, m.DiscoveryProfile, m.PackingProfile):
                assert not s.query(model).filter_by(traveler_id=wren.id).count()

    @pytest.mark.parametrize("when", ["before", "after"])
    def test_carrying_on_brings_in_those_a_stop_left_out_of_the_household(sent, monkeypatch, when):
        ada = _user("ada")
        with SessionLocal() as s:
            households.create(s, s.get(m.User, ada.id), "Imx Kelp")
        c, real, data = _web(ada), households.bring_in, _change(
            sent["zip"], edit={"people.json": _in_household})
        n = re.search(r'name="household-(\d+)"', _offer(c, data)[1])[1]

        def stops(*a):
            if when == "after":
                real(*a)
            raise OSError("no space left")
        monkeypatch.setattr(households, "bring_in", stops)
        _import(ada, data, c, **{f"household_{n}": "1"})
        assert import_jobs.state(ada.id)["status"] == "stopped"
        monkeypatch.setattr(households, "bring_in", real)
        assert c.post("/account/import/carry-on").status_code == 303
        doc = import_jobs.state(ada.id)
        assert doc["status"] == "done" and not doc["notes"]
        with SessionLocal() as s:
            assert s.query(m.TravelerIdentity).filter_by(
                owner_id=ada.id, display_name="Wren Vale").one().household_id is not None

    def test_an_import_is_nobodys_yes_and_keeps_their_own_no(sent):
        def answers(value):
            return _lofoten(lambda d: d.update(my_preferences={
                "answer": value, "answered_at": "2030-11-05T08:15:00Z"}))
        ada, ben = _user("ada"), _user("ben")
        _import(ada, _change(sent["zip"], edit=answers("yes")))
        _import(ben, _change(sent["zip"], edit=answers("no")))
        with SessionLocal() as s:
            for user, no in ((ada, False), (ben, True)):
                rows = s.query(m.TripTraveler).filter_by(trip_id=_trip(user).id).all()
                assert len(rows) == 3 and all(r.prefs_yes_at is None for r in rows)
                assert {r.traveler_id for r in rows if r.prefs_no_at} == (
                    {user.traveler_id} if no else set())

    def test_when_one_of_them_gets_an_account_here(sent):
        """§7.5: they ask to be the name on the imported trip, and an admin agrees
        (D-250). Nothing new: an imported name is like any other."""
        ada, boss, otis = _user("ada"), _user("boss", is_admin=True), _user("otis", person=False)
        _import(ada, sent["zip"])
        trip = _trip(ada).id
        c = _web(otis)
        assert c.get(f"/trips/{trip}").status_code == 404
        c.post("/account/traveller", data={"new_traveler": "Otis Brandt"})
        c.post("/account/traveller/request", data={"name": "Otis Brandt"})
        assert c.get(f"/trips/{trip}").status_code == 404            # asking isn't getting
        r = _web(boss).post(f"/users/{otis.id}/traveler/approve")
        assert r.status_code == 303 and "msg=Linked" in r.headers["location"]
        assert c.get(f"/trips/{trip}").status_code == 200
        with SessionLocal() as s:
            row = s.query(m.TripTraveler).filter_by(
                trip_id=trip, traveler_id=s.get(m.User, otis.id).traveler_id).one()
            assert row.prefs_yes_at is None

    # ------------------------------------------------------------------ keep mine
    def test_what_they_have_stays_unless_they_choose_the_archives(sent):
        ada = _user()
        with SessionLocal() as s:
            me = s.get(m.TravelerIdentity, ada.traveler_id)
            me.nationality, me.notes = "SE", "Mine"
            s.add(m.HomeProfile(traveler_id=me.id, kind="residence", label="Imx Street", country="SE"))
            s.add(m.DiscoveryProfile(traveler_id=me.id, values=discovery_values(dietary=["vegan"])))
            s.get(m.User, ada.id).ui_theme = "next-trip"
            s.commit()

        def now():
            with SessionLocal() as s:
                me = s.get(m.TravelerIdentity, ada.traveler_id)
                return (me.nationality, me.notes, me.timezone, me.display_name,
                        sorted(h.label for h in s.query(m.HomeProfile).filter_by(traveler_id=me.id)),
                        s.query(m.DiscoveryProfile).filter_by(traveler_id=me.id).one().values["food"][
                            "dietary_restrictions"],
                        s.get(m.User, ada.id).ui_theme)
        c = _web(ada)
        _import(ada, sent["zip"], c)
        assert now() == ("SE", "Mine", "Pacific/Auckland", "Imx Ada", ["Imx Street"],
                         ["vegan"], "next-trip")
        _import(ada, sent["zip"], c, value_nationality="archive", value_homes="archive",
                value_discovery="archive", value_look="archive", value_display_name="archive")
        assert now() == ("NZ", "Mine", "Pacific/Auckland", "Imx Ada", ["Auckland", "Kelp Lane 4"],
                         ["vegetarian"], "random")

    # ------------------------------------------------------------------ when it goes wrong
    def test_a_trip_that_fails_leaves_the_others_and_can_be_tried_again(monkeypatch, caplog, sent):
        ada = _user()
        c = _web(ada)
        real = archive_import.trip_rows

        def broken(doc, *a):
            made = real(doc, *a)
            if doc["name"] == "Lofoten by ferry":
                made.rows.append(m.TripActivity(trip_id="x", type=None,
                                                values={"title": "SECRET-words"}))
            return made
        monkeypatch.setattr(archive_import, "trip_rows", broken)
        doc = _import(ada, sent["zip"], c)
        assert [f["name"] for f in doc["failed"]] == ["Lofoten by ferry"]
        assert _trip(ada) is None and _trip(ada, "A plan with nothing on it") is not None
        with SessionLocal() as s:                        # nothing of it, and the rest is whole
            assert not s.query(m.TripExpense).filter_by(owner_id=ada.id).count()
            assert s.query(m.JournalEntry).filter_by(owner_id=ada.id).count() == 3
        assert "SECRET" not in caplog.text and "Try those again" in c.get("/account/import").text
        monkeypatch.setattr(archive_import, "trip_rows", real)
        assert c.post("/account/import/carry-on").status_code == 303
        doc = import_jobs.state(ada.id)
        assert doc["status"] == "done" and not doc["failed"]
        trip = _trip(ada)
        with SessionLocal() as s:
            assert s.query(m.JournalEntry).filter_by(owner_id=ada.id).count() == 3
            assert s.query(m.JournalEntry).filter_by(trip_id=trip.id).count() == 1
            assert s.query(m.SavedPlaceFiling).filter_by(trip_id=trip.id).count() == 1
            assert s.query(m.Document).filter_by(trip_id=trip.id).count() == 1
            assert s.query(m.TravelItem).filter_by(trip_id=trip.id).count() == 1
        assert not list(Path(settings.export_dir).glob("*/import-account-*"))

    def test_a_restart_half_way_is_carried_on_without_doubles(monkeypatch, sent):
        ada = _user()
        c = _web(ada)
        real = archive_import.Import._journal

        def dies(self):
            raise SystemError("SECRET-the power went")
        monkeypatch.setattr(archive_import.Import, "_journal", dies)
        doc = _import(ada, sent["zip"], c)
        assert doc["status"] == "stopped" and doc["can_go_on"] and _trip(ada) is not None
        assert "Carry on" in c.get("/account/import").text
        monkeypatch.setattr(archive_import.Import, "_journal", real)
        # The daily job leaves what can still be carried on.
        import_store.sweep()
        import_jobs.sweep()
        assert c.post("/account/import/carry-on").status_code == 303
        doc = import_jobs.state(ada.id)
        assert doc["status"] == "done"
        assert all(there == here for _, there, here in doc["counts"]["rows"]), doc["counts"]["rows"]
        assert c.post("/account/import/done").status_code == 303
        assert import_jobs.state(ada.id) is None
        assert not [p for p in Path(settings.export_dir).glob("*/*") if p.is_file()]

    def test_a_state_that_says_running_after_a_restart_is_stopped(sent):
        ada = _user()
        _import(ada, sent["zip"])
        path = import_jobs._path(ada.id)
        doc = json.loads(path.read_text())
        path.write_text(json.dumps({**doc, "status": "running"}))
        assert import_jobs.state(ada.id)["status"] == "stopped"
        assert oct(path.stat().st_mode & 0o777) == "0o600"
        old = time.time() - import_jobs.KEEP_SECONDS - 60
        os.utime(path, (old, old))
        retention.run(SessionLocal)
        assert not path.exists()

    def test_an_account_on_its_way_out_gets_nothing_more(monkeypatch, sent):
        ada = _user()
        real = archive_import.Import._packing

        def leaving(self):
            with SessionLocal() as s:
                s.get(m.User, ada.id).deletion_due_at = datetime.now(timezone.utc) + timedelta(days=7)
                s.commit()
            real(self)
        monkeypatch.setattr(archive_import.Import, "_packing", leaving)
        c = _web(ada)
        at, _, form = _offer(c, sent["zip"])
        c.post(at, data=form)
        assert _trip(ada) is None and import_jobs.state(ada.id) is None
        assert not [p for p in Path(settings.export_dir).glob("*/*") if p.is_file()]

    def test_one_import_at_a_time(monkeypatch, sent):
        ada = _user()
        c = _web(ada)
        monkeypatch.setattr(import_jobs._EXECUTOR, "submit", lambda fn, *a: None)    # it is queued
        try:
            at, _, form = _offer(c, sent["zip"])
            assert c.post(at, data=form).status_code == 303
            assert import_jobs.state(ada.id)["status"] == "running"
            page = c.get("/account/import/status")
            assert page.status_code == 200 and "every 4s" in page.text
            for path in Path(settings.export_dir).glob("*/import-account-*"):
                os.utime(path, (1, 1))
            import_store.sweep()                         # hours later: still there for it
            assert list(Path(settings.export_dir).glob("*/import-account-*.taken"))
            at, _, form = _offer(c, sent["zip"])
            r = c.post(at, data=form)
            assert r.status_code == 409 and "An import is running" in r.text
        finally:
            import_jobs._LIVE.clear()
            import_store._in_use.clear()

    # ------------------------------------------------------------------ nothing leaves, nothing starts
    def test_nothing_is_looked_up_sent_mailed_or_read_by_an_ai(monkeypatch, sent):
        import socket
        ada = _user()
        c = _web(ada)
        monkeypatch.setattr(settings, "photon_url", "http://photon.test")

        def no_network(*a, **k):
            raise AssertionError("an import opened a connection")
        monkeypatch.setattr(socket, "getaddrinfo", no_network)
        monkeypatch.setattr(socket, "create_connection", no_network)
        doc = _import(ada, sent["zip"], c)
        assert doc["status"] == "done" and not doc["failed"]
        with SessionLocal() as s:
            item = s.query(m.TravelItem).filter_by(owner_id=ada.id).one()
            assert item.status["resolve"] == "needs_review" and item.review["required"] is True
            assert item.review["reasons"] == ["from_archive", "low_confidence"]
            assert item.revision == {"field_locks": ["/title"]}
            assert not item.commit and item.review.get("action_taken") is None
            event = s.query(m.AccountEvent).filter_by(user_id=ada.id, action="archive_imported").one()
            assert "Lofoten" not in (event.detail or "")
        assert c.get(f"/review/item/{item.id}").status_code == 200
        page = c.get("/inbox")
        assert page.status_code == 200 and "came with your archive" in page.text

    def test_without_a_virus_scanner_files_are_skipped_and_said(monkeypatch, sent):
        ada = _user()
        monkeypatch.setattr(settings, "clamav_url", "")
        c = _web(ada)
        _, page, _ = _offer(c, sent["zip"])
        assert "They will be skipped" in page
        doc = _import(ada, sent["zip"], c)
        assert doc["did"]["document"]["skipped"] == 1 and _trip(ada) is not None
        assert "1 file skipped" in c.get("/account/import").text
        assert ["Files", 1, 0] in doc["counts"]["rows"]

    def test_an_infected_or_unknown_file_is_refused_alone(monkeypatch, sent):
        ada = _user()

        def bad(*a):
            raise documents.Refused("the virus scanner found Imx.Virus", 422)
        monkeypatch.setattr(documents, "_scan", bad)
        doc = _import(ada, sent["zip"])
        assert doc["status"] == "done" and doc["did"]["document"]["refused"] == 1
        with SessionLocal() as s:
            assert not s.query(m.Document).filter_by(owner_id=ada.id).count()

    # ------------------------------------------------------------------ who may
    def test_only_the_person_on_the_web_after_saying_who_they_are(monkeypatch, sent):
        ada, ben = _user("ada"), _user("ben", is_admin=True)
        c = _web(ada, sure=False)
        assert "Confirm it's me" in c.get("/account/import").text.replace("&#39;", "'")
        assert _upload(c, sent["zip"]).headers["location"].startswith("/account/confirm")
        assert not list(Path(settings.export_dir).glob("*/*"))
        c = _web(ada)
        at, _, form = _offer(c, sent["zip"])
        other = _web(ben)                                # an admin is a stranger here too
        assert other.get(at).status_code == 404 and other.post(at, data=form).status_code == 404
        other.post(at + "/cancel")
        assert c.get(at).status_code == 200
        c.cookies.delete(confirm.COOKIE)
        for r in (c.get(at), c.post(at, data=form), c.post("/account/import/carry-on")):
            assert r.status_code == 303 and r.headers["location"].startswith("/account/confirm")
        bearer = TestClient(app, follow_redirects=False, headers={"Authorization": f"Bearer {authn.issue_access_token(ada)}"})
        for method, url in (("GET", "/account/import"), ("POST", "/account/import"), ("GET", at),
                            ("POST", at), ("GET", "/account/import/status"),
                            ("POST", "/account/import/carry-on"), ("POST", "/account/import/done")):
            assert bearer.request(method, url).status_code == 403, url
            assert TestClient(app).request(method, url, follow_redirects=False).status_code in (
                303, 401), url
        c = _web(ada)
        monkeypatch.setattr(settings, "demo_mode", True)
        assert c.get("/account/import").status_code == 404 and _upload(c, b"x").status_code == 404
        monkeypatch.setattr(settings, "demo_mode", False)
        monkeypatch.setattr(settings, "auth_required", False)
        assert TestClient(app).get("/account/import").status_code == 404

    def test_an_account_with_no_traveller_is_asked_for_one_first(sent):
        ada = _user(person=False)
        c = _web(ada)
        assert "/account/traveller" in c.get("/account/import").text
        assert _upload(c, sent["zip"]).status_code == 409

    # ------------------------------------------------------------------ hostile files
    def _set(path, value):
        """fn(document): set `path`, a list of keys, to `value`."""
        def fn(d):
            for key in path[:-1]:
                d = d[key]
            d[path[-1]] = value
        return fn

    @pytest.mark.parametrize("path, value, says", [
        (["start_date"], "2031-02-30", "a date"),
        (["start_date"], "0001-01-01", "a date"),
        (["end_date"], "2040-01-01", "longer than 5 years"),
        (["name"], "x" * 201, "a text longer"),
        (["cancel_reason"], "x" * 301, None),
        (["expenses", 0, "amount"], "9" * 30, "an amount"),
        (["expenses", 0, "currency"], "EURO", "currency"),
        (["expenses", 0, "payer"], "t99", "the form"),
        (["expenses", 0, "title"], "x" * 201, "a text longer"),
        (["discover", "findings", 0, "items", 0, "lat"], 1e9, "on the map"),
        (["packing", "items", 0, "quantity"], 2**40, "a number larger"),
        (["timeline", 0, "id"], "", "the form"),
    ])
    def test_a_trip_that_cannot_be_right_is_named_and_the_rest_comes(sent, path, value, says):
        ada = _user()
        c = _web(ada)

        def edit(d):
            if path[0] == "discover":
                d["discover"]["findings"][0]["items"][0]["lon"] = 1.0
            _set(path, value)(d)
        data = _change(sent["zip"], edit=_lofoten(edit))
        r = _upload(c, data)
        if r.status_code == 400:                         # the schema says so already
            assert says is None or path[-1] in ("currency", "amount", "id"), r.text[-500:]
            return
        page = c.get(r.headers["location"]).text
        if says is None:
            return
        assert "Can&#39;t be brought over" in page or "Can't be brought over" in page
        assert says in page
        doc = _import(ada, data, c, trip_0="1", trip_1="1")          # ticked by hand
        assert doc["status"] == "done"
        assert len(doc["trips"]) == 1 and doc["trips"][0]["name"] == "A plan with nothing on it"
        # The counts are lower without it, so the summary says which trip and why.
        [left] = doc["counts"]["unfit"]
        assert left["name"] in page and says in left["why"]
        done = c.get("/account/import").text
        assert "couldn't be brought over" in done and says in done and "kept what couldn't come" in done

def test_the_summary_names_some_trips_it_left_out_and_counts_the_rest(monkeypatch, sent):
    monkeypatch.setattr(import_jobs, "NAMED", 1)
    ada = _user()
    c = _web(ada)
    data = _change(sent["zip"], edit={"trips/": lambda d: d.update(
        start_date="2030-01-01", end_date="2040-01-01")})
    doc = _import(ada, data, c)
    assert not doc["trips"] and len(doc["counts"]["unfit"]) == 1
    more = doc["counts"]["unfit_more"]
    assert more and f"and {more} more trip" in c.get("/account/import").text
    # A clean import says nothing about trips that couldn't come.
    ben = _user("ben")
    c = _web(ben)
    assert _import(ben, sent["zip"], c)["counts"]["unfit"] == []
    assert "couldn't" not in c.get("/account/import").text


    def test_hostile_text_is_only_text_and_the_pages_still_open(sent):
        ada = _user()
        bad = "javascript:alert(1)"
        xss = "<script>alert('imx')</script>"

        def trip(d):
            d["name"] = xss
            item = next(i for i in d["timeline"] if i["type"] == "dining")
            item["values"].update(mapLink=bad, sourceLink=bad, name=xss, surprise="x")
            d["timeline"].append({**copy.deepcopy(item), "id": "arx-1", "type": "teleport"})
            finding = d["discover"]["findings"][0]
            finding["body_md"], finding["data"] = f"[x]({bad}) {xss}", {"tips": 7, "a": [bad, None]}
            finding["items"][0].update(website=bad, extra={"rank": [1], "url": bad})
            d["planned_costs"][0]["sources"] = [{"url": bad, "title": xss}]
            d["packing"]["plan"].update(context={"nights": "many", "legs": 3}, warnings=[7, None],
                                        tasks=["x", {"title": 5}], archetypes={"x": "y"})
        data = _change(sent["zip"], edit={
            "trips/": lambda d: trip(d) if d["name"] == "Lofoten by ferry" else None,
            "places.json": lambda d: [p.update(source_url=bad, name=xss) for p in d["places"]],
            "journal.json": lambda d: [e.update(body=xss, values={"mood": [bad]})
                                       for e in d["entries"]],
            "profile/packing.json": lambda d: [i.update(reorder_url=bad) for i in d["inventory"]],
            "profile/discovery.json": lambda d: d["profile"].update(values={"dietary": 5, "x": [{}]}),
        })
        c = _web(ada)
        _, page, _ = _offer(c, data)
        assert xss not in page and "kind this server" in page and "web addresses" in page
        doc = _import(ada, data, c)
        assert doc["status"] == "done" and not doc["failed"], doc
        tid = next(t["id"] for t in doc["trips"] if t["name"] != "A plan with nothing on it")
        for url in (f"/trips/{tid}", f"/trips/{tid}?tab=discover", f"/trips/{tid}?tab=packing",
                    f"/trips/{tid}/packing", "/trips", "/places", "/journal", "/account/import",
                    "/trips/settings/discovery-profile", "/trips/settings/packing-profile", "/inbox", "/"):
            r = c.get(url)
            assert r.status_code in (200, 303, 404), (url, r.status_code)
            assert xss not in r.text and f'href="{bad}' not in r.text, url
        with SessionLocal() as s:
            assert s.query(m.TripActivity).filter_by(trip_id=tid, type="teleport").count() == 0
            assert s.query(m.InventoryItem).filter_by(user_id=ada.id).one().reorder_url is None

    @pytest.mark.parametrize("change", [
        {"manifest": {"format_version": 2}}, {"manifest": {"format": "other"}},
        {"manifest": {"server_id": "x" * 40}}, {"drop": ["journal.json"]},
        {"edit": {"journal.json": lambda d: d.pop("entries")}},
        {"edit": {"places.json": lambda d: d["places"].append(d["places"][0])}},
        {"edit": {"documents/index.json": lambda d: d["documents"][0].update(sha256="b" * 64)
                  or d["documents"][1].update(sha256="b" * 64)}},
        {"edit": {"trips/": lambda d: d.update(id="0" * 8)}},
    ])
    def test_a_damaged_archive_is_refused_whole(sent, change):
        ada = _user()
        before = _counts()
        r = _upload(_web(ada), _change(sent["zip"], **change))
        assert r.status_code == 400, r.status_code
        assert _counts() == before and not list(Path(settings.export_dir).glob("*/import-*"))

    def test_a_trip_file_is_not_an_archive_and_the_limits_hold(monkeypatch, tmp_path, sent):
        path = tmp_path / "a.zip"
        path.write_bytes(sent["zip"])
        archive_rows.check(path, MAX)
        for name, value in (("MAX_JSON_TOTAL", 1000), ("MAX_TRIPS", 2), ("MAX_PERSONS", 1),
                            ("MAX_ALL_ITEMS", 3), ("MAX_ALL_LINES", 10)):
            with monkeypatch.context() as mp:
                mp.setattr(archive_rows, name, value)
                with pytest.raises(BadArchive):
                    archive_rows.check(path, MAX)
        with monkeypatch.context() as mp:                # one trip that is too much is left out
            mp.setattr(archive_rows, "MAX_LINES_ON_TRIP", 10)
            trips = archive_rows.check(path, MAX)["trips"]
            assert ["more on it" in t["problem"] for t in trips] == [
                t["name"] == "Lofoten by ferry" for t in trips]
        path.write_bytes(_change(sent["zip"], manifest={"scope": "trip"}))
        with pytest.raises(BadArchive):
            archive_rows.check(path, MAX)

    def test_every_value_is_held_to_its_column():
        with pytest.raises(archive_rows.Unfit):
            archive_rows.make(m.Trip, name="x" * 201)
        with pytest.raises(archive_rows.Unfit):
            archive_rows.make(m.PackingItem, quantity=2**31)
        with pytest.raises(archive_rows.Unfit):
            archive_rows.make(m.SavedPlace, lat=float("inf"))

    def test_a_full_disk_refuses_the_upload_before_reading_it(monkeypatch, sent):
        ada = _user()
        monkeypatch.setattr(import_jobs, "_free_bytes", lambda: 1000)
        assert _upload(_web(ada), sent["zip"]).status_code == 507

    def test_the_summary_ends_with_what_to_do_next(sent):
        ada = _user()
        c = _web(ada)
        _import(ada, sent["zip"], c)
        page = c.get("/account/import").text
        assert "Ines&#39;s birthday (items: 0, expenses: 1, comments: 0)" in page
        for words in ("Your import is done", "What to do next", "/settings/integrations",
                      "/capture/setup", "/inbox", "delete it there"):
            assert words in page, words
        for url in ("/settings/integrations", "/capture/setup", "/inbox", "/account"):
            assert c.get(url).status_code == 200, url
        assert "/account/import" in c.get("/account").text
