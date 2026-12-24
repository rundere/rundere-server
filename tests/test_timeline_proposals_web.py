"""SPEC-8 §16.3/§16.4, D-252/D-253 (YONDER-406), part 4: the web timeline's
proposals — how each state renders, the Unscheduled and Notes groups, Move
to…, lock / Lock all and their Undo, unlock, discard, the day-start setting,
and that only the trip's editors get any of it. The API is tested in
test_timeline_proposals_api.py. All names, places and times are invented."""
import html
import json
import re
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    from fastapi.testclient import TestClient
    DEPS = True
except ImportError:
    DEPS = False

DAY = "2031-05-02"

if DEPS:
    from app import authn, demo
    from app.config import settings
    from app.db import SessionLocal, engine
    from app.main import app
    from app.models import Base, Trip, TripActivity, TripMember, User

    Base.metadata.create_all(engine)
    client = TestClient(app)

    @pytest.fixture()
    def world(monkeypatch):
        monkeypatch.setattr(settings, "auth_required", True)
        tag = uuid.uuid4().hex[:6]
        with SessionLocal() as s:
            users = {n: User(username=f"tpw-{n}-{tag}", auth_source="local")
                     for n in ("owner", "viewer", "stranger")}
            s.add_all(users.values())
            s.flush()
            trips = [Trip(name=f"Tpw trip {tag} {i}", source="manual",
                          owner_id=users["owner"].id, start_date="2031-05-01",
                          end_date="2031-05-04") for i in (1, 2)]
            s.add_all(trips)
            s.flush()
            trip, other = trips
            acts = {
                "firm": TripActivity(trip_id=trip.id, type="event", starts_at=f"{DAY}T10:00",
                                     values={"name": "Example fair", "when": f"{DAY}T10:00"}),
                "late": TripActivity(trip_id=trip.id, type="event", starts_at=f"{DAY}T19:00",
                                     values={"name": "Example concert", "when": f"{DAY}T19:00",
                                             "endWhen": f"{DAY}T21:00"}),
                "proposal": TripActivity(trip_id=trip.id, type="event", starts_at="",
                                         values={"name": "Example tapas crawl"}),
                "note": TripActivity(trip_id=trip.id, type="note", starts_at="",
                                     values={"title": "Example packing note"}),
                "elsewhere": TripActivity(trip_id=other.id, type="event",
                                          starts_at=f"{DAY}T13:00",
                                          values={"name": "Example other trip",
                                                  "when": f"{DAY}T13:00"}),
            }
            s.add_all([TripMember(trip_id=trip.id, user_id=users["viewer"].id),
                       *acts.values()])
            s.commit()
            ids = {"trip": trip.id, "other": other.id,
                   **{n: u.id for n, u in users.items()},
                   **{k: a.id for k, a in acts.items()}}
            cookies = {n: {settings.auth_cookie_name: authn.issue_access_token(u)}
                       for n, u in users.items()}
        yield ids, cookies
        with SessionLocal() as s:
            for tid in (ids["trip"], ids["other"]):
                s.query(TripActivity).filter_by(trip_id=tid).delete()
                s.query(TripMember).filter_by(trip_id=tid).delete()
                s.query(Trip).filter_by(id=tid).delete()
            s.query(User).filter(User.id.in_([ids[n] for n in ("owner", "viewer", "stranger")])
                                 ).delete(synchronize_session=False)
            s.commit()

    def _url(ids, key, step):
        return f"/trips/{ids['trip']}/activity/{ids[key]}/{step}"

    def _row(aid):
        with SessionLocal() as s:
            a = s.get(TripActivity, aid)
            s.expunge(a)
            return a

    def _card(html, aid):
        """One activity's <details> card."""
        m = re.search(rf'<details class="bp-act[^"]*"\s+id="act-{aid}".*?</details>', html, re.S)
        return m.group(0) if m else ""

    def _move(ids, cookies, key, **form):
        return client.post(_url(ids, key, "move"), data=form, cookies=cookies["owner"])

    # ------------------------------------------------------------ rendering

    def test_each_state_renders_for_an_editor(world):
        ids, ck = world
        _move(ids, ck, "late", day=DAY, time="14:00")             # firm, change proposed
        html = client.get(f"/trips/{ids['trip']}", cookies=ck["owner"]).text
        late = _card(html, ids["late"])
        assert "is-proposed" in late and "<s class=\"yn-was\"" in late and "7:00 PM" in late
        assert "2:00 PM" in late and "Proposed by" in late and "Lock in" in late
        assert "Discard proposal" in late
        firm = _card(html, ids["firm"])
        assert "is-proposed" not in firm and "Unlock" in firm and "Move to…" in firm
        pure = _card(html, ids["proposal"])
        assert "Proposed</span>" in pure and "Dismiss" in pure
        # Notes after every day; Unscheduled in its own tray beside them (§16.4).
        # The Note is firm, with no controls to move it.
        assert html.index(f"act-{ids['firm']}") < html.index('id="tl-notes"') \
            < html.index('id="tl-tray"') < html.index('id="tl-unscheduled"')
        note = _card(html, ids["note"])
        assert "Move to…" not in note and "Unlock" not in note and "is-proposed" not in note
        assert "1 proposed change" in html and "Lock all" in html and "1 unscheduled" in html

    def test_a_viewer_sees_firm_times_and_no_proposal(world):
        ids, ck = world
        _move(ids, ck, "late", day=DAY, time="14:00")
        html = client.get(f"/trips/{ids['trip']}", cookies=ck["viewer"]).text
        late = _card(html, ids["late"])
        assert "7:00 PM" in late and "2:00 PM" not in late and "is-proposed" not in late
        assert f"act-{ids['proposal']}" not in html and "tl-unscheduled" not in html
        assert "yn-propbar" not in html and "Move to…" not in html
        assert f'hx-post="/trips/{ids['trip']}/lock"' not in html
        assert f"act-{ids['note']}" in html                       # Notes are firm: everyone

    # ------------------------------------------------------------ steps

    def test_move_to_a_time_then_lock_and_undo(world):
        ids, ck = world
        r = _move(ids, ck, "late", day="2031-05-03", time="14:00")
        assert r.status_code == 200 and 'id="timeline-body"' in r.text
        assert r.headers.get("HX-Trigger") == "rundere:timeline"
        row = _row(ids["late"])
        assert (row.proposed_start, row.proposed_end) == ("2031-05-03T14:00", "2031-05-03T16:00")
        assert row.values["when"] == f"{DAY}T19:00"               # firm until locked
        r = client.post(_url(ids, "late", "lock"), cookies=ck["owner"])
        assert r.status_code == 200 and "Locked in." in r.text and "Undo" in r.text
        assert _row(ids["late"]).values["when"] == "2031-05-03T14:00"
        undo = re.search(r'name="undo" value="([^"]+)"', r.text).group(1)
        undo = undo.replace("&#34;", '"').replace("&quot;", '"')
        r = client.post(f"/trips/{ids['trip']}/lock/undo", data={"undo": undo},
                        cookies=ck["owner"])
        assert "Undone." in r.text
        row = _row(ids["late"])
        assert row.values["when"] == f"{DAY}T19:00" and row.values["endWhen"] == f"{DAY}T21:00"
        assert row.starts_at == f"{DAY}T19:00" and row.proposed_start == "2031-05-03T14:00"

    @pytest.mark.parametrize("said, kept", [("owner", True), ("stranger", False), (7, False)])
    def test_undo_keeps_who_proposed_it(world, said, kept):
        """What the page sends back isn't trusted to name just anyone."""
        ids, ck = world
        _move(ids, ck, "late", day="2031-05-03", time="14:00")
        assert _row(ids["late"]).proposed_by == ids["owner"]
        r = client.post(_url(ids, "late", "lock"), cookies=ck["owner"])
        undo = json.loads(html.unescape(re.search(r'name="undo" value="([^"]+)"', r.text).group(1)))
        assert undo[0]["proposed_by"] == ids["owner"]
        undo[0]["proposed_by"] = ids.get(said, said)
        r = client.post(f"/trips/{ids['trip']}/lock/undo", data={"undo": json.dumps(undo)},
                        cookies=ck["owner"])
        assert "Undone." in r.text
        assert _row(ids["late"]).proposed_by == (ids["owner"] if kept else None)

    def test_undo_leaves_an_item_changed_since(world):
        ids, ck = world
        _move(ids, ck, "late", day="2031-05-03", time="14:00")
        r = client.post(_url(ids, "late", "lock"), cookies=ck["owner"])
        undo = re.search(r'name="undo" value="([^"]+)"', r.text).group(1).replace("&#34;", '"')
        _move(ids, ck, "late", day="2031-05-04", time="09:00")   # someone moved it again
        r = client.post(f"/trips/{ids['trip']}/lock/undo", data={"undo": undo},
                        cookies=ck["owner"])
        assert "Changed since" in r.text
        assert _row(ids["late"]).proposed_start == "2031-05-04T09:00"
        # Another trip's item in the payload is ignored.
        forged = json.dumps([{"id": ids["elsewhere"], "proposed_start": f"{DAY}T13:00",
                              "when": "2031-01-01T00:00", "starts_at": "2031-01-01T00:00"}])
        client.post(f"/trips/{ids['trip']}/lock/undo", data={"undo": forged},
                    cookies=ck["owner"])
        assert _row(ids["elsewhere"]).starts_at == f"{DAY}T13:00"

    def test_move_with_no_time_follows_the_drop_rules_and_day_start(world):
        ids, ck = world
        _move(ids, ck, "proposal", day=DAY)                       # after the day's last item
        assert _row(ids["proposal"]).proposed_start == f"{DAY}T20:00"
        _move(ids, ck, "proposal", day="2031-05-04")              # an empty day: day start
        assert _row(ids["proposal"]).proposed_start == "2031-05-04T08:00"
        r = client.post("/account/day-start", data={"day_start_time": "07:30"},
                        cookies=ck["owner"], follow_redirects=False)
        assert r.status_code == 303
        _move(ids, ck, "proposal", day="2031-05-03")
        assert _row(ids["proposal"]).proposed_start == "2031-05-03T07:30"
        _move(ids, ck, "proposal", day=DAY, after_id=ids["firm"])
        assert _row(ids["proposal"]).proposed_start == f"{DAY}T11:00"
        r = _move(ids, ck, "proposal", day=DAY, after_id=ids["elsewhere"])
        assert r.status_code == 400
        bad = client.post("/account/day-start", data={"day_start_time": "25:00"},
                          cookies=ck["owner"], follow_redirects=False)
        assert "err=" in bad.headers["location"]

    def test_lock_all_unlock_discard_and_unschedule(world):
        ids, ck = world
        _move(ids, ck, "late", day=DAY, time="15:00")
        _move(ids, ck, "proposal", day=DAY, time="12:00")
        r = client.post(f"/trips/{ids['trip']}/lock", cookies=ck["owner"])
        assert "Locked in 2 items." in r.text
        assert _row(ids["proposal"]).starts_at == f"{DAY}T12:00"
        # Unlock keeps it on its day as a proposal; withdraw then unschedules it.
        client.post(_url(ids, "firm", "unlock"), cookies=ck["owner"])
        row = _row(ids["firm"])
        assert row.starts_at == "" and row.proposed_start == f"{DAY}T10:00"
        r = client.post(_url(ids, "firm", "proposal/withdraw"), cookies=ck["owner"])
        assert "Moved to Unscheduled." in r.text and _row(ids["firm"]).proposed_start is None
        # Discard on a firm item keeps the booking.
        _move(ids, ck, "late", day=DAY, time="18:00")
        r = client.post(_url(ids, "late", "proposal/withdraw"), cookies=ck["owner"])
        assert "Proposal discarded." in r.text
        assert _row(ids["late"]).starts_at == f"{DAY}T15:00"
        # Move to Unscheduled on a firm item: unlock, then unschedule (the shortcut).
        _move(ids, ck, "late", day="unscheduled")
        row = _row(ids["late"])
        assert row.starts_at == "" and row.proposed_start is None and "when" not in row.values

    def test_a_note_refuses_every_step(world):
        ids, ck = world
        for step in ("move", "lock", "unlock", "proposal/withdraw"):
            r = client.post(_url(ids, "note", step), data={"day": DAY, "time": "09:00"},
                            cookies=ck["owner"])
            assert r.status_code == 409, step
        assert client.get(_url(ids, "note", "move"), cookies=ck["owner"]).status_code == 409

    def test_the_move_dialog(world):
        ids, ck = world
        r = client.get(_url(ids, "late", "move"), cookies=ck["owner"])
        assert r.status_code == 200 and "2031-05-01" in r.text and "Unscheduled" in r.text
        assert 'value="19:00"' in r.text and "yn-move-unlock" in r.text

    # ------------------------------------------------------------ scoping

    def test_only_editors_may_move_or_lock(world, monkeypatch):
        ids, ck = world
        _move(ids, ck, "late", day=DAY, time="14:00")
        steps = [("post", _url(ids, "firm", "move"), {"day": DAY, "time": "15:00"}),
                 ("post", _url(ids, "late", "lock"), None),
                 ("post", _url(ids, "firm", "unlock"), None),
                 ("post", _url(ids, "late", "proposal/withdraw"), None),
                 ("post", f"/trips/{ids['trip']}/lock", None),
                 ("post", f"/trips/{ids['trip']}/lock/undo", {"undo": "[]"}),
                 ("get", _url(ids, "firm", "move"), None)]
        for who, code in (("viewer", 403), ("stranger", 404)):
            for method, url, data in steps:
                kw = {"data": data} if data else {}
                r = getattr(client, method)(url, cookies=ck[who], **kw)
                assert r.status_code == code, (who, url, r.status_code)
        firm, late = _row(ids["firm"]), _row(ids["late"])
        assert firm.starts_at == f"{DAY}T10:00" and firm.proposed_start is None
        assert late.values["when"] == f"{DAY}T19:00" and late.proposed_start == f"{DAY}T14:00"
        # An item of another trip, through this trip's URL: not found.
        r = client.post(f"/trips/{ids['trip']}/activity/{ids['elsewhere']}/lock",
                        cookies=ck["owner"])
        assert r.status_code == 404
        # A demo server's visitors see the proposals but get no handles, and no writes.
        monkeypatch.setattr(demo, "read_only", lambda: True)
        html = client.get(f"/trips/{ids['trip']}", cookies=ck["owner"]).text
        assert "is-proposed" in _card(html, ids["late"])
        assert "Move to…" not in html and f'hx-post="/trips/{ids['trip']}/lock"' not in html
        assert client.post(steps[0][1], data=steps[0][2],
                           cookies=ck["owner"]).status_code == 403

    # ------------------------------------------------------------ dragging (part 4b)

    def test_editors_get_drag_handles_and_empty_days(world):
        ids, ck = world
        html = client.get(f"/trips/{ids['trip']}", cookies=ck["owner"]).text
        assert 'data-drag="1"' in html and 'data-day-start="08:00"' in html
        late = _card(html, ids["late"])
        assert 'data-movable="1"' in late and f'data-start="{DAY}T19:00"' in late
        assert 'data-firm="1"' in late and "yn-drag-handle" in late
        assert 'data-movable' not in _card(html, ids["note"])     # a Note never moves
        # The trip's empty days are drop targets (§16.3: they land at the day start).
        for day in ("2031-05-01", "2031-05-03", "2031-05-04"):
            assert f'class="bp-group yn-tl-empty-day" data-day="{day}"' in html
        # The tray is always there for them, even with nothing in it, as a drop target.
        client.post(_url(ids, "proposal", "move"), data={"day": DAY, "time": "12:00"},
                    cookies=ck["owner"])
        html = client.get(f"/trips/{ids['trip']}", cookies=ck["owner"]).text
        assert 'id="tl-tray"' in html and 'data-drop="unscheduled"' in html
        assert "has-tray-items" not in html                       # no side panel when empty
        r = client.post("/account/day-start", data={"day_start_time": "07:30"},
                        cookies=ck["owner"], follow_redirects=False)
        html = client.get(f"/trips/{ids['trip']}", cookies=ck["owner"]).text
        assert 'data-day-start="07:30"' in html

    def test_no_drag_for_a_viewer_or_a_demo_visitor(world, monkeypatch):
        ids, ck = world
        html = client.get(f"/trips/{ids['trip']}", cookies=ck["viewer"]).text
        assert "data-drag" not in html and "data-movable" not in html
        assert "yn-tl-empty-day" not in html and 'id="tl-tray"' not in html
        monkeypatch.setattr(demo, "read_only", lambda: True)
        html = client.get(f"/trips/{ids['trip']}", cookies=ck["owner"]).text
        assert "data-drag" not in html and "data-movable" not in html
        assert "yn-drag-handle" not in html and "yn-tl-empty-day" not in html
        # The demo visitor still sees the Unscheduled item, in its tray, read-only.
        assert 'id="tl-unscheduled"' in html and 'data-drop="unscheduled"' in html

    def test_the_drag_script_is_served_and_needs_no_inline_code(world):
        ids, ck = world
        html = client.get(f"/trips/{ids['trip']}", cookies=ck["owner"]).text
        assert "/trips/static/timeline-drag.js" in html
        js = client.get("/trips/static/timeline-drag.js")
        assert js.status_code == 200 and "/move" in js.text and "eval(" not in js.text
