"""SPEC-8 §16.7, D-261 (YONDER-418): the day view — one day of the timeline as
an hour grid. Where each item goes (the pure layout), who sees what on the grid,
and the same-day guard on the web and API moves. Moving and locking themselves
are the timeline's and are tested in test_timeline_proposals_*.py. All names,
places and times are invented."""
import re
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.trips import dayview  # noqa: E402

DAY = "2031-06-03"


def _it(start, end="", type_="event", title="x"):
    return {"start": start, "end": end, "end_label": "",
            "row": {"id": title, "title": title, "type": type_}}


# ---------------------------------------------------------------- layout

def test_a_timed_item_is_a_block_from_its_start_to_its_end():
    g = dayview.layout(DAY, [_it(f"{DAY}T09:30", f"{DAY}T11:00"),
                             _it(f"{DAY}T14:00"),                       # no end: an hour
                             _it(f"{DAY}T22:00", "2031-06-04T06:00")])  # past midnight
    assert [(b["top"], b["bottom"]) for b in g["blocks"]] == \
        [(570, 660), (840, 900), (1320, 1440)]
    assert g["all_day"] == []


def test_untimed_and_later_days_go_in_the_all_day_strip():
    hotel = _it(f"{DAY}T15:00", "2031-06-06T11:00", type_="lodging", title="hotel")
    hotel["end_label"] = "11:00 AM"
    items = [_it(DAY, title="date-only"), hotel, _it("", title="unscheduled"),
             _it("2031-06-02T09:00", title="yesterday")]
    first = dayview.layout(DAY, items)
    assert [b["row"]["title"] for b in first["blocks"]] == ["hotel"]
    assert [(a["row"]["title"], a["first_day"]) for a in first["all_day"]] == [("date-only", True)]
    # Owner, 2026-12-08: a multi-day item shows on every day it spans.
    assert [a["note"] for a in dayview.layout("2031-06-04", items)["all_day"]] == ["night 2"]
    last = dayview.layout("2031-06-06", items)["all_day"]
    assert [(a["note"], a["first_day"]) for a in last] == [("until 11:00 AM", False)]


def test_overlapping_items_sit_side_by_side():
    g = dayview.layout(DAY, [_it(f"{DAY}T10:00", f"{DAY}T12:00", title="a"),
                             _it(f"{DAY}T11:00", f"{DAY}T11:30", title="b"),
                             _it(f"{DAY}T11:30", f"{DAY}T12:30", title="c"),
                             _it(f"{DAY}T15:00", title="d")])
    lanes = {b["row"]["title"]: (b["lane"], b["lanes"]) for b in g["blocks"]}
    # b and c don't overlap each other, so c reuses b's lane; d is on its own.
    assert lanes == {"a": (0, 2), "b": (1, 2), "c": (1, 2), "d": (0, 1)}


# ---------------------------------------------------------------- the web and API

try:
    from fastapi.testclient import TestClient
    DEPS = True
except ImportError:
    DEPS = False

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
            users = {n: User(username=f"dv-{n}-{tag}", auth_source="local")
                     for n in ("owner", "viewer", "stranger")}
            s.add_all(users.values())
            s.flush()
            trip = Trip(name=f"Dv trip {tag}", source="manual", owner_id=users["owner"].id,
                        start_date="2031-06-02", end_date="2031-06-05")
            s.add(trip)
            s.flush()
            acts = {
                "museum": TripActivity(trip_id=trip.id, type="event", starts_at=f"{DAY}T10:00",
                                       values={"name": "Example museum", "when": f"{DAY}T10:00",
                                               "endWhen": f"{DAY}T12:00"}),
                "idea": TripActivity(trip_id=trip.id, type="event", starts_at="",
                                     proposed_start=f"{DAY}T18:00",
                                     values={"name": "Example supper idea"}),
                "festival": TripActivity(trip_id=trip.id, type="event", starts_at=DAY,
                                         values={"name": "Example street festival", "when": DAY,
                                                 "endWhen": "2031-06-05"}),
                "note": TripActivity(trip_id=trip.id, type="note", starts_at=f"{DAY}T08:00",
                                     values={"title": "Example timed note", "when": f"{DAY}T08:00"}),
            }
            s.add_all([TripMember(trip_id=trip.id, user_id=users["viewer"].id), *acts.values()])
            s.commit()
            ids = {"trip": trip.id, **{n: u.id for n, u in users.items()},
                   **{k: a.id for k, a in acts.items()}}
            cookies = {n: {settings.auth_cookie_name: authn.issue_access_token(u)}
                       for n, u in users.items()}
        yield ids, cookies
        with SessionLocal() as s:
            s.query(TripActivity).filter_by(trip_id=ids["trip"]).delete()
            s.query(TripMember).filter_by(trip_id=ids["trip"]).delete()
            s.query(Trip).filter_by(id=ids["trip"]).delete()
            s.query(User).filter(User.id.in_([ids[n] for n in ("owner", "viewer", "stranger")])
                                 ).delete(synchronize_session=False)
            s.commit()

    def _grid(ids, cookies, who, day=DAY):
        return client.get(f"/trips/{ids['trip']}/day/{day}", cookies=cookies[who])

    def _block(html, aid):
        m = re.search(rf'<div class="yn-dv-block[^"]*"[^>]*data-id="{aid}"[^>]*>', html)
        return m.group(0) if m else ""

    def test_an_editor_sees_proposals_and_can_move_all_but_a_note(world):
        ids, ck = world
        r = _grid(ids, ck, "owner")
        assert r.status_code == 200 and 'data-drag="1"' in r.text
        museum, idea, note = (_block(r.text, ids[k]) for k in ("museum", "idea", "note"))
        assert "--top:600;--len:120" in museum and 'data-movable="1"' in museum
        assert "is-proposed" in idea and "--top:1080" in idea and 'data-movable="1"' in idea
        assert note and 'data-movable="1"' not in note
        # The trip's days around it, and each day on the timeline opens its grid.
        assert f"/day/2031-06-02" in r.text and f"/day/2031-06-04" in r.text
        page = client.get(f"/trips/{ids['trip']}", cookies=ck["owner"]).text
        assert f'hx-get="/trips/{ids["trip"]}/day/{DAY}"' in page

    def test_a_viewer_sees_firm_items_only_and_no_handles(world):
        ids, ck = world
        # A proposal to move the museum: the viewer still sees it at 10:00.
        client.post(f"/trips/{ids['trip']}/activity/{ids['museum']}/move",
                    data={"day": DAY, "time": "15:00", "same_day": "1"}, cookies=ck["owner"])
        r = _grid(ids, ck, "viewer")
        assert r.status_code == 200
        assert "--top:600;" in _block(r.text, ids["museum"])
        assert ids["idea"] not in r.text and "data-movable" not in r.text
        assert 'data-drag="1"' not in r.text and "same_day" not in r.text

    def test_a_demo_visitor_gets_no_handles(world, monkeypatch):
        ids, ck = world
        monkeypatch.setattr(demo, "read_only", lambda: True)
        r = _grid(ids, ck, "owner")
        assert r.status_code == 200 and "data-movable" not in r.text and "/lock" not in r.text

    def test_a_stranger_or_a_bad_day_is_not_found(world):
        ids, ck = world
        assert _grid(ids, ck, "stranger").status_code == 404
        assert _grid(ids, ck, "owner", day="2031-13-40").status_code == 404

    def test_the_grid_never_moves_an_item_to_another_day(world):
        ids, ck = world
        url = f"/trips/{ids['trip']}/activity/{ids['museum']}/move"
        r = client.post(url, data={"day": "2031-06-04", "time": "09:00", "same_day": "1"},
                        cookies=ck["owner"])
        assert r.status_code == 409
        r = client.post(url, data={"day": "unscheduled", "same_day": "1"}, cookies=ck["owner"])
        assert r.status_code == 409
        with SessionLocal() as s:
            assert s.get(TripActivity, ids["museum"]).proposed_start is None
        r = client.post(url, data={"day": DAY, "time": "13:15", "same_day": "1"},
                        cookies=ck["owner"])
        assert r.status_code == 200
        with SessionLocal() as s:
            a = s.get(TripActivity, ids["museum"])
            assert (a.proposed_start, a.proposed_end, a.starts_at) == \
                (f"{DAY}T13:15", f"{DAY}T15:15", f"{DAY}T10:00")

    def test_a_date_only_item_given_a_time_still_spans_its_days(world):
        ids, ck = world
        client.post(f"/trips/{ids['trip']}/activity/{ids['festival']}/move",
                    data={"day": DAY, "time": "11:00", "same_day": "1"}, cookies=ck["owner"])
        assert "--top:660;--len:780" in _block(_grid(ids, ck, "owner").text, ids["festival"])
        for who in ("owner", "viewer"):
            assert "Example street festival · day 2" in _grid(ids, ck, who, day="2031-06-04").text

    def test_the_api_honours_same_day(world):
        ids, ck = world
        h = {"Authorization": f"Bearer {ck['owner'][settings.auth_cookie_name]}"}
        url = f"/api/v1/trips/{ids['trip']}/activities/{ids['idea']}/proposal"
        r = client.put(url, json={"start": "2031-06-04T18:00", "same_day": True}, headers=h)
        assert r.status_code == 409
        r = client.put(url, json={"start": f"{DAY}T19:30", "same_day": True}, headers=h)
        assert r.status_code == 200 and r.json()["proposed_starts_at"] == f"{DAY}T19:30"
