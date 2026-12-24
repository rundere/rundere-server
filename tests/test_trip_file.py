"""The trip file (SPEC-13 §7.6, §7.7, §7.8, D-276): one trip as a zip its owner
can send, and importing it. What may leave, what a hostile file can't do, and
that a second import adds nothing.

Run: pytest tests/test_trip_file.py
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
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    from fastapi.testclient import TestClient
    import jsonschema
    DEPS = True
except ImportError:
    DEPS = False

if DEPS:
    from app import (account_purge, archive, archive_read, authn, confirm, demo, import_store,
                     retention, trip_file)
    from app import models as m
    from app.archive_read import BadArchive, Limits
    from app.config import settings
    from app.db import SessionLocal, engine
    from app.main import app
    from app.trips.types import all_types
    from resolve.routing import decode_polyline, encode_polyline

    m.Base.metadata.create_all(engine)
    PW = "tfx-correct-horse"
    OTHER_SERVER = "11111111-2222-4333-8444-555555555555"
    PIN = {"points": [{"role": "place", "label": "Kelp Lane 4", "lat": 64.1, "lon": -21.9,
                       "source": "photon", "address": "Kelp Lane 4, Reykjavik"}],
           "key": "digest-of-values", "complete": True, "at": "2026-01-01T00:00:00+00:00"}

    @pytest.fixture(autouse=True)
    def env(tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "auth_required", True)
        monkeypatch.setattr(settings, "auth_cookie_secure", False)
        monkeypatch.setattr(settings, "export_dir", str(tmp_path / "exports"))
        confirm._attempts._hits.clear()
        yield tmp_path
        with SessionLocal() as s:
            uids = [i for (i,) in s.query(m.User.id).filter(m.User.username.like("tfx-%"))]
            trips = [i for (i,) in s.query(m.Trip.id).filter(
                m.Trip.owner_id.in_(uids) | m.Trip.name.like("Tfx %"))]
            acts = [i for (i,) in s.query(m.TripActivity.id).filter(
                m.TripActivity.trip_id.in_(trips))]
            s.query(m.TripActivityTraveler).filter(
                m.TripActivityTraveler.activity_id.in_(acts)).delete(synchronize_session=False)
            for model in (m.TripActivity, m.TripTraveler, m.TripMember, m.TripExpense):
                s.query(model).filter(model.trip_id.in_(trips)).delete(synchronize_session=False)
            s.query(m.Trip).filter(m.Trip.id.in_(trips)).delete(synchronize_session=False)
            for model in (m.Origin, m.AccountEvent):
                s.query(model).filter(model.user_id.in_(uids)).delete(synchronize_session=False)
            s.query(m.User).filter(m.User.id.in_(uids)).delete(synchronize_session=False)
            s.query(m.TravelerIdentity).filter(
                m.TravelerIdentity.owner_id.in_(uids)
                | m.TravelerIdentity.display_name.like("Tfx %")).delete(synchronize_session=False)
            s.commit()

    # ------------------------------------------------------------------ helpers
    def _user(name, **kw):
        with SessionLocal() as s:
            t = m.TravelerIdentity(display_name=f"Tfx {name.title()}")
            s.add(t)
            s.flush()
            u = m.User(username=f"tfx-{name}", email=f"{name}@example.test", auth_source="local",
                       password_hash=authn.hash_password(PW), traveler_id=t.id, **kw)
            s.add(u)
            s.commit()
            s.expunge(u)
            return u

    def _web(user, sure=True):
        c = TestClient(app, follow_redirects=False)
        c.cookies.set(settings.auth_cookie_name, authn.issue_web_token(user))
        if sure:
            r = c.post("/account/confirm", data={"password": PW, "next": "/trips/import"})
            assert r.status_code == 303 and r.headers["location"] == "/trips/import"
        return c

    def _person(owner, name):
        with SessionLocal() as s:
            t = m.TravelerIdentity(display_name=name, kind="guest", owner_id=owner.id)
            s.add(t)
            s.commit()
            return t.id

    def _trip(owner, *, with_ids=(), items=(), **kw):
        """A trip of `owner`'s. `items`: (type, values, extra columns)."""
        with SessionLocal() as s:
            t = m.Trip(**{"name": "Tfx Iceland", "start_date": "2027-05-01",
                          "end_date": "2027-05-09", "owner_id": owner.id, **kw})
            s.add(t)
            s.flush()
            for tid in (owner.traveler_id, *with_ids):
                s.add(m.TripTraveler(trip_id=t.id, traveler_id=tid))
            for atype, values, extra in items:
                s.add(m.TripActivity(trip_id=t.id, type=atype, values=values,
                                     **{"starts_at": values.get("when") or "", **extra}))
            s.commit()
            return t.id

    def _make(user, trip_id, **ticked):
        with SessionLocal() as s:
            return trip_file.build(s, s.get(m.User, user.id), s.get(m.Trip, trip_id), **ticked)

    def _open(data):
        zf = zipfile.ZipFile(io.BytesIO(data))
        manifest = json.loads(zf.read("manifest.json"))
        return manifest, json.loads(zf.read(manifest["files"][0]["path"]))

    def _item(**kw):
        return {"id": "a-1", "type": "dining", "cancelled_at": None, "cancel_reason": None,
                "values": {"when": "2027-05-02T19:00", "name": "Kelp House"}, "geo": None,
                "for": [], **kw}

    def _doc(**kw):
        return {"id": "t-1", "name": "Tfx Sent", "start_date": "2027-05-01",
                "end_date": "2027-05-09", "cancelled_at": None, "cancel_reason": None,
                "notes": None, "timeline": [_item()],
                "travellers": [{"ref": "t1", "name": "Kenji Sato", "is_me": True},
                               {"ref": "t2", "name": "Mum", "is_me": False}], **kw}

    def _zip(doc=None, *, manifest=None, data=None, extra=(), path=None, method=zipfile.ZIP_DEFLATED):
        """A trip file from another server, with anything about it changed."""
        doc = _doc() if doc is None else doc
        data = json.dumps(doc).encode() if data is None else data
        path = path or f"trips/{doc['id']}.json"
        head = {"format": "rundere-archive", "format_version": 1, "scope": "trip",
                "server_version": "5.3.0", "server_id": OTHER_SERVER,
                "exported_at": "2027-01-02T03:04:05Z", "made_by": "Kenji Sato",
                "includes": {"notes": False, "booking_references": False},
                "files": [{"path": path, "section": "trip", "bytes": len(data), "count": None,
                           "sha256": hashlib.sha256(data).hexdigest()}], **(manifest or {})}
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", compression=method) as zf:
            zf.writestr("manifest.json", json.dumps(head))
            zf.writestr(path, data)
            for name, body in extra:
                zf.writestr(name, body)
        return out.getvalue()

    def _read(data, tmp_path):
        p = tmp_path / "upload.zip"
        p.write_bytes(data)
        return trip_file.read(p)

    def _upload(c, data):
        return c.post("/trips/import", files={"file": ("whatever ../../x.zip", data)})

    def _import(user, data, c=None, **form):
        """Upload and confirm. Returns the new trip's id."""
        c = c or _web(user)
        r = _upload(c, data)
        assert r.status_code == 303, r.text
        r = c.post(r.headers["location"], data=form)
        assert r.status_code == 303, r.text
        return r.headers["location"].removeprefix("/trips/")

    def _trips(user):
        with SessionLocal() as s:
            return s.query(m.Trip).filter_by(owner_id=user.id).count()

    # ------------------------------------------------------------------ what leaves
    def test_every_field_of_every_type_is_sorted():
        """A new activity field stays off the file until someone decides when it
        may be on it, and the schema and the importer know it."""
        props = archive_read.schema("trip-file")["properties"]["timeline"]["items"]["properties"]
        for t in all_types():
            f = trip_file.FIELDS[t.key]
            placed = [*f.always, *f.booking, *f.notes]
            assert sorted(placed) == sorted(x["key"] for x in t.fields), t.key
            assert set(placed) <= set(props["values"]["properties"]), t.key

    def _full_trip(owner):
        everything = []
        for t in all_types():
            values = {f["key"]: f"tfx-{t.key}-{f['key']}" for f in t.fields}
            values |= {"when": "2027-05-02T10:00", "mapLink": "https://maps.google.com/maps?q=1,2",
                       "sourceLink": f"https://booking.example.com/{t.key}?code=SECRET",
                       "stray": "tfx-stray"}
            if "endWhen" in {f["key"] for f in t.fields}:
                values["endWhen"] = "2027-05-02T12:00"
            else:
                values.pop("endWhen", None)
            everything.append((t.key, values, {}))
        return _trip(owner, notes="tfx-trip-notes", theme="desert", expense_currency="ISK",
                     items=everything)

    def test_notes_and_booking_references_only_when_ticked():
        ana = _user("ana")
        tid = _full_trip(ana)
        plain = _make(ana, tid)
        manifest, doc = _open(plain)
        text = json.dumps(doc)
        for hidden in ("SECRET", "confirmation", "-seat", "-cabin", "notes\"", "tfx-note-",
                       "tfx-trip-notes", "tfx-stray", "desert", "ISK"):
            if hidden == "notes\"":
                assert doc["notes"] is None and '"notes": "' not in text
            else:
                assert hidden not in text, hidden
        assert "note" not in {i["type"] for i in doc["timeline"]}
        assert manifest["includes"] == {"notes": False, "booking_references": False}

        _, doc = _open(_make(ana, tid, booking=True))
        text = json.dumps(doc)
        assert "tfx-event-seat" in text and "tfx-cruise-cabin" in text and "SECRET" in text
        assert "tfx-dining-notes" not in text and "tfx-note-" not in text
        _, doc = _open(_make(ana, tid, notes=True))
        text = json.dumps(doc)
        assert "tfx-dining-notes" in text and "tfx-note-text" in text and "tfx-trip-notes" in text
        assert "SECRET" not in text and "tfx-event-seat" not in text
        assert "tfx-stray" not in json.dumps(_open(_make(ana, tid, notes=True, booking=True))[1])

    def test_a_map_field_holding_another_link_counts_as_a_booking_reference():
        ana = _user("ana")
        tid = _trip(ana, items=[("tour", {"when": "2027-05-02", "name": "Whales",
                                          "mapLink": "https://tickets.example.com/SECRET"}, {})])
        assert "SECRET" not in json.dumps(_open(_make(ana, tid))[1])

    @pytest.mark.parametrize("link, leaves", [
        ("https://www.google.com/maps/place/Kelp/@64.1,-21.9,17z", True),
        ("https://www.google.co.uk/maps?q=Kelp", True),
        ("https://maps.google.is/?q=Kelp", True),
        ("https://maps.app.goo.gl/abc", True),
        ("https://goo.gl/maps/abc", True),
        ("https://maps.apple.com/?q=Kelp", True),
        ("https://maps.apple/p/abc", True),
        ("https://www.google.com/maps/@64.1,-21.9,12z", True),
        ("https://www.google.com/maps/dir/Harbour/Kelp%2FHouse", True),
        ("https://www.google.com/maps/d/viewer?mid=abc", True),
        ("https://maps.apple.com/place?place-id=I1", True),
        ("https://google.zz/maps?c=SECRET", False),
        ("https://www.google.com.zz/maps?c=SECRET", False),
        ("https://www.google.com/maps/../url?q=SECRET", False),
        ("https://www.google.com/maps/place/%2e%2E/../url?q=SECRET", False),
        ("https://www.google.com/maps/%252e%252e/url?q=SECRET", False),
        ("https://www.google.com/maps/place/..%2f..%2furl?q=SECRET", False),
        ("https://www.google.com/maps/..\\url?q=SECRET", False),
        ("https://www.google.com/maps/other/SECRET", False),
        ("https://maps.apple.com/other/SECRET", False),
        ("https://google.evil.example/maps?c=SECRET", False),
        ("https://calendar.google.com/x?next=/maps&t=SECRET", False),
        ("https://maps.google.com.evil.example/maps?c=SECRET", False),
        ("https://www.google.com/url?q=/maps&c=SECRET", False),
        ("https://www.google.com/mapsSECRET", False),
        ("https://SECRET@www.google.com/maps", False),
        ("https://goo.gl/SECRET/maps", False),
        ("https://[SECRET/maps", False),
    ])
    def test_only_a_link_to_a_map_leaves_without_booking_references(link, leaves):
        ana = _user("ana")
        tid = _trip(ana, items=[("tour", {"when": "2027-05-02", "name": "Kelp", "mapLink": link}, {})])
        (item,) = _open(_make(ana, tid))[1]["timeline"]
        assert item["values"].get("mapLink") == (link if leaves else None)

    def _at(source, lat, label="Kelp House", role="place", address=None):
        return {"role": role, "label": label, "lat": lat, "lon": -21.9, "source": source,
                "address": address}

    def _geo(*points, **kw):
        return {"geo": {"points": list(points), "key": "k", "complete": True, **kw}}

    def test_a_pin_leaves_only_with_the_field_it_came_from():
        """SPEC-13 §7.6: the place a kept-back link leads to is kept back too."""
        ana = _user("ana")
        link = "https://www.google.com/maps/place/x/@64.5,-21.9,17z"
        road = {"polyline": encode_polyline([(64.51, -21.9), (64.6, -21.9)]), "distance_km": 77.7,
                "duration_minutes": 14, "provider": "osrm"}
        day = {"when": "2027-05-02"}
        tid = _trip(ana, items=[
            ("lodging", {**day, "name": "Kelp House", "sourceLink": link}, _geo(_at("link", 64.51))),
            ("taxi", {**day, "from": "Harbour", "to": "Kelp House"}, _geo(
                _at("photon", 64.2, "Harbour", "from", "Harbour Rd 1, Reykjavik"),
                _at("trip", 64.51, role="to"))),           # the stay's pin, copied
            ("drive", {**day, "from": "Harbour", "sourceLink": link}, _geo(
                _at("photon", 64.52, "Secret Stop", "from"), _at("link", 64.53, role="to"),
                route=road)),
            ("dining", {**day, "name": "Kelp Bar", "sourceLink": link}, _geo(
                _at("photon", 64.3, "Kelp Bar"))),
            ("event", {**day, "name": "Gig", "sourceLink": "Re: your booking"}, _geo(
                _at("capture", 64.4, "Gig, Table SECRET", address="Backstage 9"))),
            ("tour", {**day, "name": "Whales", "mapLink": "https://google.evil.example/maps"},
             _geo(_at("link", 64.54, "Whales"))),
            ("tour", {**day, "name": "Seals", "mapLink": link.replace("64.5", "64.61")}, _geo(_at("link", 64.61, "Seals")))])

        def pins(**ticked):
            _, doc = _open(_make(ana, tid, **ticked))
            return doc, {i["values"].get("name") or i["type"]: [
                (p["lat"], p["label"]) for p in (i["geo"] or {"points": []})["points"]]
                for i in doc["timeline"]}
        doc, got = pins()
        assert got == {"Kelp House": [], "taxi": [(64.2, "Harbour")], "drive": [],
                       "Kelp Bar": [(64.3, "Kelp Bar")], "Gig": [(64.4, "Gig")], "Whales": [],
                       "Seals": [(64.61, "Seals")]}
        text = json.dumps(doc)
        for hidden in ("64.5", "77.7", road["polyline"], "SECRET", "Secret Stop", "Backstage"):
            assert hidden not in text, hidden
        doc, got = pins(booking=True)
        assert got["Kelp House"] == [(64.51, "Kelp House")] and len(got["taxi"]) == 2
        assert [i["geo"]["route"]["distance_km"] for i in doc["timeline"]
                if i["type"] == "drive"] == [77.7]

    @pytest.mark.parametrize("change", ["nothing", "deleted", "link changed", "link removed",
                                        "cancelled", "type changed", "only proposed"])
    def test_a_copied_pin_stays_behind_whatever_became_of_the_first(change):
        """D-292: the taxi's pin was copied from the stay, which got it from a link that
        is kept back. The taxi doesn't record that, and the stay may not be there to ask.
        With booking references in the file it goes only where the stay's own pin does."""
        ana = _user("ana")
        link = "https://www.google.com/maps/place/x/@64.5,-21.9,17z"
        day = {"when": "2027-05-02"}
        tid = _trip(ana, items=[
            ("lodging", {**day, "name": "Kelp House", "sourceLink": link}, _geo(_at("link", 64.51))),
            ("taxi", {**day, "from": "Harbour", "to": "Kelp House"}, _geo(
                _at("photon", 64.2, "Harbour", "from"), _at("trip", 64.51, role="to")))])
        with SessionLocal() as s:
            stay = s.query(m.TripActivity).filter_by(trip_id=tid, type="lodging").one()
            if change == "deleted":
                s.delete(stay)
            elif change == "link changed":                 # and found again, somewhere else
                stay.values = {**stay.values, "sourceLink": link.replace("64.5", "64.7")}
                stay.geo = _geo(_at("link", 64.71))["geo"]
            elif change == "link removed":
                stay.values, stay.geo = {**day, "name": "Kelp House"}, None
            elif change == "cancelled":
                stay.cancelled_at = datetime.now(timezone.utc)
            elif change == "type changed":
                stay.type, stay.values, stay.geo = "note", {**day, "title": "Kelp House"}, None
            elif change == "only proposed":
                stay.starts_at, stay.values = "", {"name": "Kelp House", "sourceLink": link}
                stay.proposed_start, stay.proposed_at = "2027-05-02T15:00", datetime.now(timezone.utc)
            s.commit()

        there = change in ("nothing", "cancelled")

        def taxi(**ticked):
            _, doc = _open(_make(ana, tid, **ticked))
            assert there and ticked or "64.51" not in json.dumps(doc)
            (item,) = [i for i in doc["timeline"] if i["type"] == "taxi"]
            return [p["lat"] for p in item["geo"]["points"]], item["geo"]["complete"]
        assert taxi() == ([64.2], False)
        assert taxi(booking=True) == (([64.2, 64.51], True) if there else ([64.2], False))

    def test_a_copied_pin_goes_with_one_that_is_in_the_file():
        """Found from words the file holds: nothing to keep back. Not when that item has
        more stops than an item may, and is sent without its pins."""
        ana, day = _user("ana"), {"when": "2027-05-02"}
        walk = ("tour", {**day, "name": "Kelp House"}, _geo(_at("trip", 64.51)))
        for stops, sent in ((1, 2), (trip_file.MAX_STOPS + 1, 0)):
            tid = _trip(ana, items=[walk, ("dining", {**day, "name": "Kelp House"}, _geo(
                *[_at("photon", 64.51 + n) for n in range(stops)]))])
            _, doc = _open(_make(ana, tid))
            assert len([i for i in doc["timeline"] if i["geo"]]) == sent

    def test_a_trip_that_ends_on_the_last_day_there_is_still_opens():
        ana = _user("ana")
        tid = _trip(ana, start_date="9999-12-30", end_date="9999-12-31", items=[
            ("dining", {"when": "9999-12-31T19:00", "name": "Kelp House"}, {})])
        with SessionLocal() as s:
            (aid,) = s.query(m.TripActivity.id).filter_by(trip_id=tid).one()
        c = _web(ana, sure=False)
        for page in ("", "/day/9999-12-31", f"/activity/{aid}/move"):
            r = c.get(f"/trips/{tid}{page}")
            assert r.status_code == 200 and "9999" in r.text, page

    def test_a_very_full_real_trip_goes_there_and_back(tmp_path):
        """A trip someone made always fits: 1,500 items with every field filled in,
        6,000 pins and a million characters."""
        ana = _user("ana")
        per_item = 1_000_000 // 1500 - 120                 # the rest of an item is about 120
        items = []
        for n in range(1500):
            when = f"2027-05-{1 + n % 9:02d}T{n % 24:02d}:{n // 9 % 60:02d}"
            values = {"when": when, "endWhen": when, "airline": "Kelp Air", "flightNumber": f"KA {n}",
                      "from": "AAA", "to": "BBB", "confirmation": f"K{n:05}",
                      "mapLink": "https://maps.apple.com/?q=Kelp", "sourceLink": "Your booking",
                      "notes": _words(n, per_item)}
            points = [_at("airport", n % 80 + k / 10, "AAA", "from") for k in range(4)]
            items.append(("flight", values, _geo(*points)))
        tf = _read(_make(ana, _trip(ana, items=items), notes=True, booking=True), tmp_path)
        got = tf.trip["timeline"]
        assert (len(got), sum(len(i["values"]) for i in got)) == (1500, 15_000)
        assert sum(len(i["geo"]["points"]) for i in got) == 6000
        assert sum(len(t) for i in got for t in i["values"].values()) > 900_000
        assert archive_read.count_values(json.dumps(tf.trip).encode()) < trip_file.LIMITS.max_values / 1.5

    def test_a_file_made_here_is_never_one_we_would_refuse(tmp_path):
        ana = _user("ana")
        for wrong in ({"end_date": "9999-12-31"}, {"start_date": "2027-05-01", "end_date": "2127-05-01"},
                      {"items": [("tour", {"when": "0027-05-02", "name": "Typo"}, {})]}):
            r = _web(ana, sure=False).post(f"/trips/{_trip(ana, **wrong)}/trip-file")
            assert r.status_code == 409 and "date" in r.text, wrong
        points = [(10 + i / 1000, 20.0) for i in range(5000)]
        road = {"polyline": encode_polyline(points), "distance_km": 1, "duration_minutes": 1,
                "provider": "osrm"}
        tid = _trip(ana, items=[("drive", {"when": "2027-05-02", "from": "A", "to": "B"}, _geo(
            _at("photon", 10, "A", "from"), _at("photon", 15, "B", "to"), route=road))] * 30)
        tf = _read(_make(ana, tid), tmp_path)
        lines = [i["geo"]["route"]["polyline"] for i in tf.trip["timeline"]]
        assert len(lines) == 30 and sum(1 for x in lines if x) == 25
        thinned = decode_polyline(lines[0] or next(filter(None, lines)))
        assert len(thinned) == trip_file.MAX_LINE
        assert (thinned[0], thinned[-1]) == (points[0], pytest.approx(points[-1]))

    def test_the_file_names_people_and_nobodys_account():
        ana, ben = _user("ana"), _user("ben")
        mum = _person(ana, "Tfx Mum")
        tid = _trip(ana, with_ids=(ben.traveler_id, mum), items=[
            ("lodging", {"when": "2027-05-01", "name": "Kelp House"}, {"geo": PIN})])
        data = _make(ana, tid, notes=True, booking=True)
        manifest, doc = _open(data)
        assert manifest["made_by"] == "Tfx Ana"
        assert [(p["name"], p["is_me"]) for p in doc["travellers"]] == [
            ("Tfx Ana", True), ("Tfx Ben", False), ("Tfx Mum", False)]
        text = json.dumps([manifest, doc])
        for private in (ana.id, ben.id, ana.username, ben.username, "example.test",
                        "digest-of-values", "proposed"):
            assert private not in text, private
        with SessionLocal() as s:                          # no name to give: none is made up
            s.query(m.User).filter_by(id=ana.id).update({"traveler_id": None})
            s.commit()
        manifest, _ = _open(_make(ana, tid))
        assert manifest["made_by"] is None

    def test_proposals_stay_home():
        """D-252: what a view-only guest wouldn't see isn't in the file."""
        ana = _user("ana")
        tid = _trip(ana, items=[
            ("dining", {"name": "Only an idea"}, {"proposed_start": "2027-05-03T20:00"}),
            ("tour", {"name": "Undated"}, {}),
            ("dining", {"when": "2027-05-02T19:00", "name": "Firm"},
             {"proposed_start": "2027-05-04T21:30"})])
        _, doc = _open(_make(ana, tid, notes=True, booking=True))
        assert [i["values"]["name"] for i in doc["timeline"]] == ["Firm"]
        assert "2027-05-04" not in json.dumps(doc)

    def test_files_match_their_schemas_and_checksums():
        ana = _user("ana")
        data = _make(ana, _full_trip(ana), notes=True, booking=True)
        manifest, doc = _open(data)
        jsonschema.validate(manifest, archive_read.schema("trip-manifest"))
        jsonschema.validate(doc, archive_read.schema("trip-file"))
        raw = zipfile.ZipFile(io.BytesIO(data)).read(manifest["files"][0]["path"])
        assert hashlib.sha256(raw).hexdigest() == manifest["files"][0]["sha256"]

    def test_only_the_owner_downloads_it():
        ana, ben, cy = _user("ana"), _user("ben"), _user("cy")
        root = _user("root", is_admin=True)
        tid = _trip(ana, with_ids=(ben.traveler_id,), name="Tfx Ísland / ../x\"")
        with SessionLocal() as s:
            s.add(m.TripMember(trip_id=tid, user_id=cy.id))
            s.commit()
        url = f"/trips/{tid}/trip-file"
        r = _web(ana, sure=False).post(url, data={"notes": "1"})
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        assert re.fullmatch(r'attachment; filename="rundere-trip-Tfx-sland[-.x]+-\d{8}\.zip"; '
                            r"filename\*=UTF-8''rundere-trip-Tfx-%C3%8Dsland[-.x]+-\d{8}\.zip",
                            r.headers["content-disposition"]), r.headers["content-disposition"]
        assert _open(r.content)[0]["includes"] == {"notes": True, "booking_references": False}
        assert _web(ben, sure=False).post(url).status_code == 403          # travels on it
        assert _web(cy, sure=False).post(url).status_code == 403           # views it
        assert _web(_user("dee"), sure=False).post(url).status_code == 404
        assert _web(root, sure=False).post(url).status_code == 404         # an admin is a stranger
        with SessionLocal() as s:
            s.get(m.Trip, tid).owner_id = None
            s.commit()
        assert _web(root, sure=False).post(url).status_code == 403         # nobody's trip
        with SessionLocal() as s:
            s.get(m.Trip, tid).owner_id = ana.id
            s.commit()
        page = _web(ana, sure=False).get(f"/trips/{tid}").text
        assert f'action="{url}"' in page
        assert 'name="notes" value="1">' in page and 'name="booking" value="1">' in page   # off
        assert url not in _web(ben, sure=False).get(f"/trips/{tid}").text

    # ------------------------------------------------------------------ there and back
    def test_export_import_export_again_changes_only_ids():
        ana, ben = _user("ana"), _user("ben")
        mum = _person(ana, "Mum")
        when = datetime(2027, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        route = {**PIN, "points": [{**PIN["points"][0], "role": r} for r in ("from", "to")],
                 "route": {"polyline": "_izlhA~rlgdF_{geC~ywl@", "distance_km": 12.5,
                           "duration_minutes": 14, "provider": "osrm"}}
        tid = _trip(ana, with_ids=(mum,), notes="Pack light", items=[
            ("lodging", {"when": "2027-05-01", "endWhen": "2027-05-03", "name": "Kelp House",
                         "confirmation": "KH-1"}, {"geo": PIN}),
            ("drive", {"when": "2027-05-04T09:00", "from": "A", "to": "B"}, {"geo": route}),
            ("tour", {"when": "2027-05-05T09:00", "name": "Whales"},
             {"cancelled_at": when, "cancel_reason": "Too windy", "cancelled_by": ana.id}),
            ("note", {"title": "Door", "text": "Blue one"}, {})],
            cancelled_at=when, cancel_reason="Moved to June", cancelled_by=ana.id)
        with SessionLocal() as s:
            tour = s.query(m.TripActivity).filter_by(trip_id=tid, type="tour").one()
            s.add(m.TripActivityTraveler(activity_id=tour.id, traveler_id=mum))
            s.commit()
        sent = _make(ana, tid, notes=True, booking=True)

        new = _import(ben, sent)
        with SessionLocal() as s:
            t = s.get(m.Trip, new)
            assert (t.owner_id, t.source, t.cancelled_by) == (ben.id, "import", None)
            stay = s.query(m.TripActivity).filter_by(trip_id=new, type="lodging").one()
            from app.trips import geo
            assert geo._reusable(stay.geo, geo.fingerprint("lodging", stay.values))   # no lookup
            assert not s.query(m.TripActivity.id).filter(
                m.TripActivity.trip_id == new, m.TripActivity.source_item_key.isnot(None)).all()
            # Ben said he isn't on it, so he isn't; nobody on it has a login.
            on_it = {i.traveler_id for i in s.query(m.TripTraveler).filter_by(trip_id=new)}
            people = s.query(m.TravelerIdentity).filter(m.TravelerIdentity.id.in_(on_it)).all()
            assert {(p.display_name, p.owner_id, p.generic, p.kind) for p in people} == {
                ("Tfx Ana", ben.id, True, "guest"), ("Mum", ben.id, True, "guest")}
            assert not s.query(m.User).filter(m.User.traveler_id.in_(on_it)).count()

        def bare(data):
            _, doc = _open(data)
            names = {p["ref"]: p["name"] for p in doc["travellers"]}
            doc["travellers"] = sorted(names.values())
            for item in doc["timeline"]:
                item["for"] = [names[r] for r in item["for"]]
                del item["id"]
            doc["timeline"].sort(key=json.dumps)
            return {k: v for k, v in doc.items() if k != "id"}
        assert bare(_make(ben, new, notes=True, booking=True)) == bare(sent)
        assert _trips(ana) == 1                            # the sender's trip is untouched

    def test_importing_twice_adds_nothing_and_says_so():
        ben = _user("ben")
        c = _web(ben)
        new = _import(ben, _zip(), c)
        r = _upload(c, _zip())
        page = c.get(r.headers["location"]).text
        assert "You already have this trip" in page and f'href="/trips/{new}"' in page
        assert "Import this trip" not in page
        again = c.post(r.headers["location"])              # pressed anyway, from an old page
        assert again.headers["location"] == r.headers["location"]
        assert _trips(ben) == 1
        with SessionLocal() as s:
            assert s.query(m.TripActivity).filter_by(trip_id=new).count() == 1
            assert s.query(m.TravelerIdentity).filter_by(owner_id=ben.id).count() == 2

    def test_a_trip_deleted_since_comes_back_only_if_asked():
        ben = _user("ben")
        c = _web(ben)
        new = _import(ben, _zip(), c)
        assert c.post(f"/trips/{new}/delete").status_code == 200
        r = _upload(c, _zip())
        assert "deleted it since" in c.get(r.headers["location"]).text
        assert c.post(r.headers["location"]).headers["location"] == r.headers["location"]
        assert _trips(ben) == 0
        back = c.post(r.headers["location"], data={"again": "1", "with-t2": "mine"})
        assert _trips(ben) == 1
        r = _upload(c, _zip())                             # and it is known again
        assert back.headers["location"] in c.get(r.headers["location"]).text

    def test_the_owners_own_file_on_the_same_server_is_the_trip_they_have():
        ana = _user("ana")
        tid = _trip(ana)
        c = _web(ana)
        page = c.get(_upload(c, _make(ana, tid)).headers["location"]).text
        assert "You already have this trip" in page and f'href="/trips/{tid}"' in page

    def test_an_import_says_nothing_about_someone_elses_trip():
        """The same file for a person the trip isn't shared with is just a file."""
        ana, ben = _user("ana"), _user("ben")
        tid = _trip(ana)
        sent = _make(ana, tid)
        c = _web(ben)
        page = c.get(_upload(c, sent).headers["location"]).text
        assert "already" not in page and tid not in page
        new = _import(ben, sent, c)
        assert _web(ana, sure=False).get(f"/trips/{new}").status_code == 404
        assert _web(_user("root", is_admin=True), sure=False).get(f"/trips/{new}").status_code == 404

    # ------------------------------------------------------------------ people
    def _on(trip_id):
        with SessionLocal() as s:
            ids = [t.traveler_id for t in s.query(m.TripTraveler).filter_by(trip_id=trip_id)]
            return {t.display_name: t.id for t in s.query(m.TravelerIdentity)
                    .filter(m.TravelerIdentity.id.in_(ids))}

    def test_the_sender_is_not_the_importer_and_people_are_matched_only_when_asked():
        ben = _user("ben")
        mine = _person(ben, "Mum")
        doc = _doc(timeline=[_item(**{"for": ["t1"]})])
        c = _web(ben)
        where = _upload(c, _zip(doc)).headers["location"]
        page = c.get(where).text
        assert "Kenji Sato (made the file)" in page and 'name="with-t2"' in page
        assert 'name="with-t1"' not in page
        assert not re.search(r'<option value="t\d" selected', page)
        on = _on(_import(ben, _zip(doc), c))
        assert set(on) == {"Kenji Sato", "Mum (2)"} and mine not in on.values()

        doc["id"] = "t-2"
        new = _import(ben, _zip(doc), c, me="t1", **{"with-t2": "mine"})
        assert _on(new) == {"Tfx Ben": ben.traveler_id, "Mum": mine}
        with SessionLocal() as s:
            act = s.query(m.TripActivity).filter_by(trip_id=new).one()
            assert [r.traveler_id for r in s.query(m.TripActivityTraveler)
                    .filter_by(activity_id=act.id)] == [ben.traveler_id]
            # Importing it as themself is their own yes (D-289), and nobody else's.
            assert [r.traveler_id for r in s.query(m.TripTraveler).filter_by(trip_id=new)
                    if r.prefs_yes_at is not None] == [ben.traveler_id]

    def test_a_name_never_reaches_someone_with_a_login():
        """Being on the roster opens a trip to a login (D-199), so a file, even
        with the box forged, can't put one there."""
        ana, ben = _user("ana"), _user("ben")
        with SessionLocal() as s:                          # Ben made Ana's person; she signed up
            s.get(m.TravelerIdentity, ana.traveler_id).owner_id = ben.id
            s.commit()
        doc = _doc(travellers=[{"ref": "t1", "name": "Tfx Ana", "is_me": True}])
        c = _web(ben)
        assert 'name="with-t1"' not in c.get(_upload(c, _zip(doc)).headers["location"]).text
        new = _import(ben, _zip(doc), c, **{"with-t1": "mine"})
        assert _on(new).keys() == {"Tfx Ana (2)"}
        assert _web(ana, sure=False).get(f"/trips/{new}").status_code == 404

    def test_two_of_the_same_name_stay_two_people():
        ben = _user("ben")
        mum = _person(ben, "Mum")
        doc = _doc(travellers=[{"ref": f"t{n}", "name": "Mum", "is_me": False} for n in (1, 2)])
        on = _on(_import(ben, _zip(doc), **{"with-t1": "mine", "with-t2": "mine"}))
        assert on.keys() == {"Mum", "Mum (2)"} and on["Mum"] == mum

    # ------------------------------------------------------------------ the pages
    def test_the_preview_shows_what_comes_and_what_doesnt():
        ben = _user("ben")
        doc = _doc(name="Tfx <script>alert(1)</script>", timeline=[
            _item(), _item(id="a-2", cancelled_at="2027-01-01T00:00:00Z"),
            _item(id="a-3", type="submarine"),
            _item(id="a-4", type="flight", values={"when": "2027-05-01T08:00"})])
        c = _web(ben)
        page = c.get(_upload(c, _zip(doc, manifest={"made_by": "<b>Kenji</b>"})).headers["location"]).text
        assert "<script>alert" not in page and "<b>Kenji" not in page and "&lt;b&gt;Kenji" in page
        for line in ("Restaurant: 2", "Flight: 1", "1 of these is cancelled", "May 1, 2027",
                     "1 timeline item of a kind", "Notes: the sender didn"):
            assert line in page, line
        assert _trips(ben) == 0                            # looking writes nothing

    def test_importing_asks_who_you_are_and_needs_the_web():
        ben = _user("ben")
        c = _web(ben, sure=False)
        for r in (c.get("/trips/import"), _upload(c, _zip())):
            assert r.headers["location"] == "/account/confirm?next=%2Ftrips%2Fimport"
        assert not list(Path(settings.export_dir).glob("*/*"))       # nothing was kept
        assert 'href="/trips">Cancel' in c.get("/account/confirm?next=/trips/import").text
        token = authn.issue_access_token(ben) if hasattr(authn, "issue_access_token") else "x"
        bearer = TestClient(app, follow_redirects=False, headers={"authorization": f"Bearer {token}"})
        assert bearer.get("/trips/import").status_code in (303, 403)
        assert 'href="/trips/import"' in _web(ben).get("/trips").text

    def test_an_upload_belongs_to_one_person():
        ben, cy = _user("ben"), _user("cy", is_admin=True)
        c, other = _web(ben), _web(cy)
        where = _upload(c, _zip()).headers["location"]
        assert other.get(where).status_code == 404
        assert other.post(where).status_code == 404
        other.post(where + "/cancel")
        assert c.get(where).status_code == 200
        for odd in ("x", "import-trip-", "*"):
            assert c.get(f"/trips/import/{odd}").status_code in (404, 303), odd
        newer = _upload(c, _zip()).headers["location"]     # one at a time
        assert c.get(where).status_code == 404 and c.get(newer).status_code == 200
        assert f'href="{newer}"' in c.get("/trips/import").text
        c.post(newer + "/cancel")
        assert c.post(newer).status_code == 404 and _trips(ben) == 0

    def test_the_upload_is_removed_after_the_import_when_it_expires_and_with_the_account():
        ben = _user("ben")
        c = _web(ben)
        folder = Path(settings.export_dir) / ben.id
        _import(ben, _zip(), c)
        assert list(folder.iterdir()) == []
        where = _upload(c, _zip()).headers["location"]
        (kept,) = folder.iterdir()
        assert kept.stat().st_mode & 0o077 == 0
        old = time.time() - import_store.TTL - 5
        os.utime(kept, (old, old))
        assert c.get(where).status_code == 404
        retention.run(SessionLocal, mailbox=False)
        assert not kept.exists()
        _upload(c, _zip())
        with SessionLocal() as s:
            res = account_purge.purge(s, ben.id)
            s.commit()
        account_purge.remove_files(res)
        assert not folder.exists()

    def test_a_failed_import_leaves_nothing_behind(monkeypatch):
        ben = _user("ben")
        c = TestClient(app, follow_redirects=False, raise_server_exceptions=False)
        c.cookies.update(_web(ben).cookies)
        where = _upload(c, _zip()).headers["location"]
        real = trip_file._remember
        monkeypatch.setattr(trip_file, "_remember", lambda *a: 1 / 0)
        assert c.post(where).status_code == 500
        with SessionLocal() as s:
            assert not s.query(m.Trip).filter_by(owner_id=ben.id).count()
            assert not s.query(m.TravelerIdentity).filter_by(owner_id=ben.id).count()
        monkeypatch.setattr(trip_file, "_remember", real)
        assert c.post(where).status_code == 303 and _trips(ben) == 1        # it can be retried

    def test_nothing_is_looked_up_or_sent(monkeypatch):
        import socket
        ben = _user("ben")
        c = _web(ben)
        monkeypatch.setattr(settings, "photon_url", "http://photon.test")

        def no_network(*a, **k):
            raise AssertionError("an import opened a connection")
        doc = _doc(timeline=[_item(values={"when": "2027-05-02", "address": "Kelp Lane 4",
                                           "mapLink": "https://maps.app.goo.gl/abc"})])
        monkeypatch.setattr(socket, "getaddrinfo", no_network)
        monkeypatch.setattr(socket, "create_connection", no_network)
        _import(ben, _zip(doc), c)

    def test_the_upload_has_its_own_size_limit(monkeypatch):
        ben = _user("ben")
        c = _web(ben)
        monkeypatch.setattr(settings, "max_request_mb", 1)
        monkeypatch.setattr(settings, "import_max_mb", 3)
        big = b"x" * (2 * 1024 * 1024)
        assert "isn't a file from" in _upload(c, big).text.replace("&#39;", "'")     # past the 1 MB
        monkeypatch.setattr(settings, "import_max_mb", 1)
        r = _upload(c, big[:-1024])                        # under the cap on the request
        assert r.status_code == 413 and "larger than 1 MB" in r.text
        assert _upload(c, big * 2).status_code == 413      # over it
        assert not list(Path(settings.export_dir).glob("*/*"))

    def test_a_demo_server_has_neither(monkeypatch):
        ana = _user("ana")
        tid = _trip(ana)
        c = _web(ana)
        monkeypatch.setattr(settings, "demo_mode", True)
        assert demo.enabled()
        assert c.get("/trips/import").status_code == 404
        assert _upload(c, _zip()).status_code == 404
        assert c.post(f"/trips/{tid}/trip-file").status_code == 403
        assert "trip-file" not in c.get(f"/trips/{tid}").text
        assert "/trips/import" not in c.get("/trips").text

    # ------------------------------------------------------------------ at the same time
    def test_one_upload_at_a_time_and_a_bad_one_replaces_nothing(monkeypatch):
        ben, cy = _user("ben"), _user("cy")
        c, other = _web(ben), _web(cy)
        first = _upload(c, _zip()).headers["location"]
        assert _upload(c, b"nonsense").status_code == 400
        assert c.get(first).status_code == 200
        real, seen = trip_file.read, []

        def slow(path):
            if not seen:                                   # while Ben's is being checked…
                seen.append(path)
                again = _upload(c, _zip())
                assert again.status_code == 409 and "still being sent" in again.text
                assert _upload(other, _zip()).status_code == 303       # …Cy isn't held up
                assert c.get(first).status_code == 200     # and nobody can see an unchecked file
                assert import_store.waiting(ben.id, "trip") == first.rsplit("/", 1)[1]
            return real(path)
        monkeypatch.setattr(trip_file, "read", slow)
        newer = _upload(c, _zip()).headers["location"]
        assert c.get(first).status_code == 404 and c.get(newer).status_code == 200
        assert len(list((Path(settings.export_dir) / ben.id).iterdir())) == 1

    def test_many_uploads_at_once_leave_one_file_and_no_errors():
        from concurrent.futures import ThreadPoolExecutor
        ben = _user("ben")
        cookies, data = _web(ben).cookies, _zip()

        def send(_):
            c = TestClient(app, follow_redirects=False, raise_server_exceptions=False)
            c.cookies.update(cookies)
            r = _upload(c, data)
            if r.status_code == 303:                       # what a browser does next
                assert c.get(r.headers["location"]).status_code in (200, 404)
            return r.status_code
        with ThreadPoolExecutor(12) as pool:
            codes = set(pool.map(send, range(48)))
        assert 303 in codes and codes <= {303, 409}
        assert len(list((Path(settings.export_dir) / ben.id).iterdir())) == 1

    @pytest.mark.parametrize("silent, whole", [(0.2, 60), (60, 0.2)])
    def test_an_upload_that_stops_arriving_lets_go(monkeypatch, silent, whole):
        """Straight to the app: the client sends half a file, then nothing (or a
        few bytes at a time, for ever)."""
        import asyncio
        from app.trips import file_routes
        ben = _user("ben")
        c = _web(ben)
        monkeypatch.setattr(file_routes, "SILENT_SECONDS", silent)
        monkeypatch.setattr(file_routes, "UPLOAD_SECONDS", whole)
        body = (b'--x\r\nContent-Disposition: form-data; name="file"; filename="t.zip"\r\n'
                b"Content-Type: application/zip\r\n\r\n" + _zip()[:200])
        sent, answer = [body], []

        async def receive():
            if sent:
                return {"type": "http.request", "body": sent.pop(), "more_body": True}
            await asyncio.sleep(3600 if silent < 1 else 0.02)
            return {"type": "http.request", "body": b"x", "more_body": True}

        async def send(message):
            answer.append(message)
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "scheme": "http",
                 "method": "POST", "path": "/trips/import", "raw_path": b"/trips/import",
                 "query_string": b"", "root_path": "", "server": ("testserver", 80),
                 "client": ("testclient", 1), "headers": [
                     (b"host", b"testserver"),
                     (b"content-type", b"multipart/form-data; boundary=x"),
                     (b"cookie", "; ".join(f"{k.name}={k.value}" for k in c.cookies.jar).encode())]}
        asyncio.run(asyncio.wait_for(app(scope, receive, send), 10))
        assert answer[0]["status"] == 408 and (b"connection", b"close") in answer[0]["headers"]
        assert not list(Path(settings.export_dir).glob("*/*"))
        assert _upload(c, _zip()).status_code == 303       # the next one isn't held up

    def test_a_failed_import_doesnt_bring_back_a_file_replaced_since():
        ben = _user("ben")
        c = _web(ben)
        old = _upload(c, _zip()).headers["location"].rsplit("/", 1)[1]
        taken = import_store.take(ben.id, "trip", old)
        newer = _upload(c, _zip()).headers["location"]
        import_store.put_back(taken)
        assert [p.name for p in taken.parent.iterdir()] == [
            f"import-trip-{newer.rsplit('/', 1)[1]}.zip"]

    def test_a_file_replaced_while_the_preview_opens_it_is_gone_not_an_error(monkeypatch):
        ben = _user("ben")
        c = _web(ben)
        where = _upload(c, _zip()).headers["location"]
        real = trip_file.read
        monkeypatch.setattr(trip_file, "read", lambda p: (p.unlink(), real(p)))
        assert c.get(where).status_code == 404

    @pytest.mark.skipif(DEPS and engine.dialect.name != "sqlite",
                        reason="Postgres makes the second import wait for the first")
    @pytest.mark.parametrize("again", [False, True])
    def test_two_imports_that_overlap_make_one_trip(tmp_path, monkeypatch, again):
        """Both looked before either wrote."""
        ben = _user("ben")
        if again:
            c = _web(ben)
            c.post(f"/trips/{_import(ben, _zip(), c)}/delete")
        tf, rival = _read(_zip(), tmp_path), _read(_zip(), tmp_path)
        real, made = trip_file.earlier, []

        def earlier(session, user, file):
            found = real(session, user, file)
            if file is tf and not made:
                made.append(None)
                with SessionLocal() as s:
                    made[0] = trip_file.import_trip(s, s.get(m.User, ben.id), rival, again=again).id
            return found
        monkeypatch.setattr(trip_file, "earlier", earlier)
        with SessionLocal() as s, pytest.raises(trip_file.Already):
            trip_file.import_trip(s, s.get(m.User, ben.id), tf, again=again)
        with SessionLocal() as s:
            assert [t.id for t in s.query(m.Trip).filter_by(owner_id=ben.id)] == made
            assert s.query(m.Origin).filter_by(user_id=ben.id, kind="trip").one().local_id == made[0]

    @pytest.mark.parametrize("key", ["mapLink", "sourceLink"])
    @pytest.mark.parametrize("link", ["https://[x/maps", "https://a]b/maps",
                                      "https://google.com:99999/maps"])
    def test_a_link_that_cannot_be_read_doesnt_break_the_trip(key, link):
        ben = _user("ben")
        c = _web(ben)
        new = _import(ben, _zip(_doc(timeline=[
            _item(values={"when": "2027-05-02", "name": "Kelp House", key: link})])), c)
        for page in ("", "/day/2027-05-02", "/timeline.pdf"):
            assert c.get(f"/trips/{new}{page}").status_code == 200, page
        assert c.post(f"/trips/{new}/trip-file").status_code == 200

    def test_another_trips_file_leaves_this_trips_items_alone():
        """Ids in a file are only what it says: a second trip can carry the first's."""
        ben = _user("ben")
        c = _web(ben)
        first = _import(ben, _zip(), c)

        def points_at():
            with SessionLocal() as s:
                row = s.query(m.Origin).filter_by(user_id=ben.id, kind="activity").one()
                act = s.get(m.TripActivity, row.local_id)
                return act and act.trip_id
        assert points_at() == first
        second = _import(ben, _zip(_doc(id="t-2")), c)
        assert points_at() == first
        c.post(f"/trips/{first}/delete")
        c.post(f"/trips/{second}/delete")
        assert points_at() is None
        back = _import(ben, _zip(), c, again="1")
        assert points_at() == back

    def test_a_failed_imports_log_holds_nothing_from_the_file(monkeypatch, caplog):
        from sqlalchemy import text
        ben = _user("ben")
        c = TestClient(app, follow_redirects=False)        # an escaped error fails the test
        c.cookies.update(_web(ben).cookies)
        where = _upload(c, _zip()).headers["location"]

        def broken(session, user, tf, rows):
            session.execute(text("INSERT INTO no_such_table VALUES (:name)"), {"name": tf.trip["name"]})
        monkeypatch.setattr(trip_file, "_remember", broken)
        r = c.post(where)
        assert r.status_code == 500 and "nothing was imported" in r.text
        assert "an import failed" in caplog.text and "in broken" in caplog.text
        assert "Tfx Sent" not in caplog.text

    # ------------------------------------------------------------------ hostile files (§7.7)
    def _road_item(n, points):
        line = encode_polyline([(10 + i / 1000, 20.0) for i in range(points)])
        return _item(id=f"d-{n}", type="drive", values={"when": "2027-05-02"}, geo={
            "points": [], "complete": True, "route": {
                "polyline": line, "distance_km": 1, "duration_minutes": 1, "provider": "osrm"}})

    def _words(seed, length):
        """Text that packs like text: a repeated word would stop at the zip's ratio."""
        lines = [hashlib.sha256(f"{seed} {n}".encode()).hexdigest() for n in range(length // 65 + 1)]
        return " ".join(lines)[:length].strip()

    def _raw(depth):
        return b'{"id": ' + b"[" * depth + b"]" * depth + b"}"

    def _bad_files():
        good = _doc()
        poly = {"points": [], "complete": True, "route": {
            "polyline": "~" * 50_000, "distance_km": 1, "duration_minutes": 1, "provider": "osrm"}}
        pin = {"role": "place", "label": "x", "lat": 1, "lon": 1, "source": "link",
               "address": None}
        docs = {
            "missing field": {k: v for k, v in good.items() if k != "start_date"},
            "no such day": _doc(start_date="2027-02-30"),
            "no such time": _doc(timeline=[_item(values={"when": "2027-05-02T25:00"})]),
            "a day before there were trips": _doc(start_date="0001-01-01"),
            "the last day there is": _doc(end_date="9999-12-31"),
            "an item in 9999": _doc(timeline=[_item(values={"when": "9999-12-31T23:00"})]),
            "an item's end in 9999": _doc(timeline=[_item(type="lodging", values={
                "when": "2027-05-02", "endWhen": "9999-12-31"})]),
            "cancelled in 9999": _doc(cancelled_at="9999-12-31T23:59:59Z"),
            "an item cancelled in year 1": _doc(timeline=[
                _item(cancelled_at="0001-01-01T00:00:00Z")]),
            "a trip of a hundred years": _doc(end_date="2127-05-01"),
            "a line break after an id": _doc(timeline=[_item(id="a-1\n")]),
            "a line break after a person": _doc(travellers=[
                {"ref": "t1\n", "name": "Mum", "is_me": False}], timeline=[]),
            "a long road line": _doc(timeline=[_road_item(1, trip_file.MAX_LINE + 1)]),
            "many road lines": _doc(timeline=[
                _road_item(n, trip_file.MAX_LINE)
                for n in range(trip_file.MAX_LINES // trip_file.MAX_LINE + 1)]),
            "too many items": _doc(timeline=[
                _item(id=f"a-{n}") for n in range(trip_file.MAX_ITEMS + 1)]),
            "too many fields filled in": _doc(timeline=[
                _item(id=f"a-{n}", type="flight", values={"when": "2027-05-02", **{k: "x" for k in (
                    "airline", "flightNumber", "from", "to", "confirmation", "notes", "sourceLink")}})
                for n in range(trip_file.MAX_FIELDS // 8 + 1)]),
            "too much text": _doc(timeline=[
                _item(id=f"a-{n}", values={"notes": _words(n, 19_900)}) for n in range(51)]),
            "too many lines": _doc(notes="a" + "\n" * 19_000 + "a"),
            "names on every item": _doc(
                travellers=[{"ref": f"t{n}", "name": f"{n:064}", "is_me": False} for n in range(100)],
                timeline=[_item(id=f"a-{n}", **{"for": [f"t{k}" for k in range(100)]})
                          for n in range(160)]),
            "too many stops": _doc(timeline=[_item(geo={
                "points": [pin] * (trip_file.MAX_STOPS + 1), "route": None, "complete": True})]),
            "too many pins": _doc(timeline=[_item(id=f"a-{n}", geo={
                "points": [pin] * trip_file.MAX_STOPS, "route": None, "complete": True})
                for n in range(trip_file.MAX_PINS // trip_file.MAX_STOPS + 1)]),
            "no such cancellation": _doc(cancelled_at="2027-13-01T00:00:00Z"),
            "blank name": _doc(name="   "),
            "long name": _doc(name="x" * 201),
            "unknown person": _doc(timeline=[_item(**{"for": ["t9"]})]),
            "one ref, two people": _doc(travellers=[good["travellers"][0]] * 2),
            "two senders": _doc(travellers=[{**p, "is_me": True} for p in good["travellers"]]),
            "one id, two items": _doc(timeline=[_item(), _item()]),
            "script link": _doc(timeline=[_item(values={"mapLink": "javascript:alert(1)"})]),
            "script source": _doc(timeline=[_item(values={"sourceLink": " JavaScript:alert(1)"})]),
            "file source": _doc(timeline=[_item(values={"sourceLink": "file:///etc/passwd"})]),
            "off the globe": _doc(timeline=[_item(geo={
                "points": [{**pin, "lat": 91}], "route": None, "complete": True})]),
            "endless road": _doc(timeline=[_item(geo=poly)]),
            "half a road": _doc(timeline=[_item(geo={**poly, "route": {
                **poly["route"], "polyline": "_izlhA"}})]),
            "values not text": _doc(timeline=[_item(values={"name": {"a": 1}})]),
            "NUL": _doc(name="a\x00b"),
            "half a character": _doc(name="a\ud800b"),
        }
        out = {k: _zip(d) for k, d in docs.items()}
        data = json.dumps(good).encode()
        line = json.loads(zipfile.ZipFile(io.BytesIO(_zip())).read("manifest.json"))["files"][0]
        out |= {
            "not a zip": b"PK not really",
            "empty": b"",
            "wrong checksum": _zip(manifest={"files": [{**line, "sha256": "0" * 64}]}),
            "wrong size": _zip(manifest={"files": [{**line, "bytes": len(data) + 1}]}),
            "understated size": _zip(manifest={"files": [{**line, "bytes": 5}]}),
            "listed twice": _zip(manifest={"files": [line, line]}),
            "not listed": _zip(extra=[("trips/t-2.json", data)]),
            "listed, not there": _zip(manifest={"files": [line, {**line, "path": "trips/t-2.json"}]}),
            "no trip": _zip(manifest={"files": []}),
            "another trip's path": _zip(path="trips/t-2.json"),
            "climbing path": _zip(extra=[("../../evil.json", b"x")]),
            "absolute path": _zip(extra=[("/etc/evil", b"x")]),
            "windows path": _zip(extra=[("..\\evil", b"x")]),
            "bzip2": _zip(method=zipfile.ZIP_BZIP2),
            "deep": _zip(data=_raw(60)),
            "very deep": _zip(data=_raw(200_000)),
            "infinite": _zip(data=data.replace(b'"t-1"', b"1e999")),
            "NaN": _zip(data=data.replace(b'"t-1"', b"NaN")),
            "repeated key": _zip(data=data.replace(b'{"id": "t-1"', b'{"id": "t-0", "id": "t-1"')),
            "not UTF-8": _zip(data=data.replace(b"Sent", b"\xff\xfe")),
            "wrong format": _zip(manifest={"format": "something-else"}),
            "older than the first": _zip(manifest={"format_version": 0}),
            "a line break after the server": _zip(manifest={"server_id": OTHER_SERVER[:35] + "\n"}),
            "too many fields": _zip({**good, **{f"k{n}": 0 for n in range(300_000)}}),
            "made up server": _zip(manifest={"server_id": "x" * 65}),
        }
        return out

    BAD = _bad_files()

    @pytest.mark.parametrize("what", BAD)
    def test_a_bad_file_is_refused_before_anything_is_written(what):
        ben = _user("ben")
        began = time.monotonic()
        r = _upload(_web(ben), BAD[what])
        assert r.status_code == 400 and 'role="alert"' in r.text
        assert time.monotonic() - began < 5
        assert _trips(ben) == 0
        assert not list(Path(settings.export_dir).glob("*/*"))

    def test_two_entries_of_one_name_are_refused(tmp_path):
        with pytest.warns(UserWarning):
            data = _zip(extra=[("trips/t-1.json", b"{}")])
        with pytest.raises(BadArchive):
            _read(data, tmp_path)
        # zipfile hides what follows a NUL in a name, so these read as the same.
        swapped = _zip(extra=[("trips/t-1.jsonX", b"{}")]).replace(
            b"trips/t-1.jsonX", b"trips/t-1.json\x00")
        with pytest.raises(BadArchive):
            _read(swapped, tmp_path)

    def test_an_encrypted_entry_is_refused(tmp_path):
        data = bytearray(_zip())
        at = data.find(b"PK\x01\x02")
        while at >= 0:
            data[at + 8] |= 1
            at = data.find(b"PK\x01\x02", at + 1)
        with pytest.raises(BadArchive):
            _read(bytes(data), tmp_path)

    def test_a_bomb_stops_at_the_limit(tmp_path):
        """Counted as it unpacks: what the zip says about itself is not asked."""
        bomb = _zip(data=b" " * (40 * 1024 * 1024))
        assert len(bomb) < 100_000
        # Say it is tiny, in the entry and the directory both.
        real = (40 * 1024 * 1024).to_bytes(4, "little")
        for data in (bomb, bomb.replace(real, (10).to_bytes(4, "little"))):
            with pytest.raises(BadArchive):
                _read(data, tmp_path)

    def test_a_file_unzipped_and_zipped_again_is_still_a_trip_file(tmp_path):
        """Zip tools add a line for each folder (7-Zip, Finder, `zip -r`)."""
        tf = _read(_zip(extra=[("trips/", b"")]), tmp_path)
        assert tf.trip["name"] == "Tfx Sent" and tf.unknown == 0
        for name in ("../", "/", "trips//", "C:/", "a/../"):
            with pytest.raises(BadArchive, match="damaged"):
                _read(_zip(extra=[(name, b"")]), tmp_path)
        with pytest.raises(BadArchive, match="damaged"):   # a folder with something in it
            _read(_zip(extra=[("trips/", b"x")]), tmp_path)
        with pytest.raises(BadArchive, match="more than"):
            with _reader(tmp_path, _zip(extra=[(f"f{n}/", b"") for n in range(20)]), max_entries=20):
                pass

    def test_a_bomb_cannot_buy_room_with_padding(tmp_path):
        """The ratio is of what is read: not of a file we ignore, nor of a size
        an entry only claims."""
        doc, spaces = json.dumps(_doc()).encode(), b" " * (8 * 1024 * 1024)     # else fine
        with pytest.raises(BadArchive, match="more than"):
            _read(_zip(data=doc + spaces, extra=[("pad.bin", os.urandom(400_000))]), tmp_path)

        data = _zip(data=doc + spaces)
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            info = zf.getinfo("trips/t-1.json")
            start = info.header_offset + 30 + len(info.filename)
            directory = zf.start_dir
        packed = info.compress_size
        pad = os.urandom(400_000)
        out = bytearray(data[:start + packed] + pad + data[directory:])
        # The entry and its line in the directory both say the padding is theirs.
        claim = (packed + len(pad)).to_bytes(4, "little")
        out[info.header_offset + 18:info.header_offset + 22] = claim
        line = out.rfind(b"PK\x01\x02")
        out[line + 20:line + 24] = claim
        end = out.rfind(b"PK\x05\x06")
        out[end + 16:end + 20] = (directory + len(pad)).to_bytes(4, "little")
        with zipfile.ZipFile(io.BytesIO(bytes(out))) as zf:
            assert zf.read("trips/t-1.json") == doc + spaces     # a zip like any other
        with pytest.raises(BadArchive, match="damaged"):
            _read(bytes(out), tmp_path)

    def _reader(tmp_path, data, **limits):
        p = tmp_path / "limits.zip"
        p.write_bytes(data)
        return archive_read.Reader(p, known=lambda n: n.startswith("trips/"), scope="trip",
                                   manifest_schema="trip-manifest", limits=Limits(**limits))

    def test_each_limit_of_the_reader(tmp_path):
        """The shared reader (also for the account import), limit by limit."""
        data = _zip(extra=[(f"other/{n}", b"x" * 50) for n in range(20)])
        with _reader(tmp_path, data) as r:
            assert r.unknown == 20 and list(r.files) == ["trips/t-1.json"]
        for tight in ({"max_entries": 21}, {"max_unpacked": 700}, {"max_manifest": 100},
                      {"max_ratio": 0, "ratio_floor": 700}):
            with pytest.raises(BadArchive, match="more than"):
                with _reader(tmp_path, data, **tight):
                    pass
        for tight in ({"max_json": 100}, {"max_values": 15}):
            with pytest.raises(BadArchive, match="more than"):
                with _reader(tmp_path, data, max_manifest=10**6, **tight) as r:
                    r.json("trips/t-1.json", "trip-file")

    def test_many_entries_are_refused_without_loading_them(tmp_path, monkeypatch):
        data = _zip(extra=[(f"o/{n}", b"") for n in range(300)])
        monkeypatch.setattr(archive_read.zipfile, "ZipFile",
                            lambda *a, **k: pytest.fail("the directory was loaded"))
        with pytest.raises(BadArchive):
            with _reader(tmp_path, data, max_entries=200):
                pass

    def test_a_newer_format_names_the_release_to_update_to(tmp_path):
        newer = {"format_version": 2, "server_version": "6.1.0", "surprise": True}
        with pytest.raises(BadArchive, match="Update this server to 6.1.0 or later"):
            _read(_zip(manifest=newer), tmp_path)
        with pytest.raises(BadArchive, match="the latest release") as why:
            _read(_zip(manifest={**newer, "server_version": "<b>visit evil.example</b>"}), tmp_path)
        assert "evil" not in str(why.value)

    def test_what_a_newer_server_added_is_ignored(tmp_path):
        """§2.3: adding a field or a file keeps the version, so it isn't an error,
        and it never reaches the database."""
        doc = _doc(owner_id="someone", role="admin", timeline=[
            _item(owner="x", values={"name": "Kelp House", "hologram": "1", "cabin": "9"})])
        head = json.loads(zipfile.ZipFile(io.BytesIO(_zip(doc))).read("manifest.json"))
        files = head["files"] + [{"path": "photos.json", "section": "photos", "sha256": "0" * 64,
                                  "bytes": 2, "count": 1}]
        tf = _read(_zip(copy.deepcopy(doc), manifest={"files": files},
                        extra=[("photos.json", b"{}")]), tmp_path)
        assert tf.trip["timeline"][0]["values"] == {"name": "Kelp House"}
        assert not {"owner_id", "role"} & set(tf.trip)
        assert tf.unknown == 6              # one file, four unknown fields, a cabin at dinner

    def test_a_whole_accounts_archive_is_not_a_trip_file(tmp_path):
        ana = _user("ana")
        p = tmp_path / "whole.zip"
        with SessionLocal() as s:
            archive.build(s, s.get(m.User, ana.id), p)
        with pytest.raises(BadArchive, match="whole account"):
            trip_file.read(p)
