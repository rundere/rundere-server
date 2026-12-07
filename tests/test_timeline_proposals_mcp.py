"""SPEC-8 §16.5, D-254 (YONDER-406), part 3: agents always propose. Every MCP
tool that puts a time on a timeline item writes it as the proposal and never
touches a firm (booked) time; there is no lock tool. A Note is the exception:
it is always firm (§16.1). All names, places and times here are invented."""
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    from app import mcp_server
    DEPS = True
except ImportError:
    DEPS = False

DAY = "2031-05-02"

if DEPS:
    from app.db import SessionLocal, engine
    from app.models import (Base, DiscoveryItem, SavedPlace, SavedPlaceFiling, Trip,
                            TripActivity, TripMember, User)

    Base.metadata.create_all(engine)

    @pytest.fixture()
    def world():
        tag = uuid.uuid4().hex[:6]
        with SessionLocal() as s:
            owner = User(username=f"tpm-owner-{tag}", auth_source="local")
            viewer = User(username=f"tpm-viewer-{tag}", auth_source="local")
            s.add_all([owner, viewer])
            s.flush()
            trip = Trip(name=f"Tpm trip {tag}", source="manual", owner_id=owner.id,
                        start_date="2031-05-01", end_date="2031-05-04")
            s.add(trip)
            s.flush()
            firm = TripActivity(trip_id=trip.id, type="event", starts_at=f"{DAY}T10:00",
                                values={"name": "Example fair", "when": f"{DAY}T10:00",
                                        "endWhen": f"{DAY}T12:00"})
            note = TripActivity(trip_id=trip.id, type="note", starts_at="",
                                values={"title": "Example reminder"})
            item = DiscoveryItem(finding_id=str(uuid.uuid4()), trip_id=trip.id,
                                 user_id=owner.id, topic="events", place_key="ZZ",
                                 kind="event", name="Example street festival",
                                 starts_on="2031-05-03")
            place = SavedPlace(owner_id=owner.id, place_key=f"other:tpm-{tag}",
                               name="Example cafe", name_key=f"example cafe {tag}")
            s.add_all([firm, note, item, place, TripMember(trip_id=trip.id, user_id=viewer.id)])
            s.commit()
            ids = {"trip": trip.id, "owner": owner.id, "viewer": viewer.id, "firm": firm.id,
                   "note": note.id, "item": item.id, "place": place.id}
        yield ids
        with SessionLocal() as s:
            s.query(SavedPlaceFiling).filter_by(trip_id=ids["trip"]).delete()
            s.query(SavedPlace).filter_by(id=ids["place"]).delete()
            s.query(DiscoveryItem).filter_by(trip_id=ids["trip"]).delete()
            s.query(TripActivity).filter_by(trip_id=ids["trip"]).delete()
            s.query(TripMember).filter_by(trip_id=ids["trip"]).delete()
            s.query(Trip).filter_by(id=ids["trip"]).delete()
            s.query(User).filter(User.id.in_([ids["owner"], ids["viewer"]])
                                 ).delete(synchronize_session=False)
            s.commit()

    @pytest.fixture()
    def as_owner(world):
        token = mcp_server._caller_id.set(world["owner"])
        yield world
        mcp_server._caller_id.reset(token)

    def _row(aid):
        with SessionLocal() as s:
            a = s.get(TripActivity, aid)
            s.expunge(a)
            return a

    def test_add_activity_with_a_time_lands_as_a_proposal(as_owner):
        ids = as_owner
        out = mcp_server.add_activity(ids["trip"], type="dining", values={
            "name": "Example bistro", "when": "2031-05-03T19:30"})
        row = _row(out["id"])
        assert row.starts_at == "" and "when" not in row.values
        assert row.proposed_start == "2031-05-03T19:30" and row.proposed_by == ids["owner"]
        assert out["plan_status"] == "proposed" and out["proposed_starts_at"] == "2031-05-03T19:30"
        out = mcp_server.add_activity(ids["trip"], type="event", values={"name": "Example walk"},
                                      starts_at="2031-05-03T09:00")
        assert _row(out["id"]).starts_at == "" and out["proposed_starts_at"] == "2031-05-03T09:00"

    def test_update_activity_proposes_and_leaves_the_booking(as_owner):
        ids = as_owner
        out = mcp_server.update_activity(ids["trip"], ids["firm"],
                                         values={"when": f"{DAY}T15:00", "notes": "later?"})
        row = _row(ids["firm"])
        assert row.starts_at == f"{DAY}T10:00"
        assert row.values["when"] == f"{DAY}T10:00" and row.values["endWhen"] == f"{DAY}T12:00"
        assert row.values["notes"] == "later?"           # non-time edits still apply
        assert (row.proposed_start, row.proposed_end) == (f"{DAY}T15:00", f"{DAY}T17:00")
        assert out["plan_status"] == "firm" and out["proposed_starts_at"] == f"{DAY}T15:00"
        # An edit with no time doesn't re-propose the booked time.
        mcp_server.update_activity(ids["trip"], ids["firm"], values={"notes": "fine"})
        assert _row(ids["firm"]).proposed_start == f"{DAY}T15:00"
        # Clearing a time is no way round it either.
        mcp_server.update_activity(ids["trip"], ids["firm"], values={"when": None})
        assert _row(ids["firm"]).values["when"] == f"{DAY}T10:00"
        mcp_server.update_activity(ids["trip"], ids["firm"], starts_at="2031-05-03T08:00")
        row = _row(ids["firm"])
        assert row.starts_at == f"{DAY}T10:00" and row.proposed_start == "2031-05-03T08:00"

    def test_a_note_stays_firm(as_owner):
        ids = as_owner
        out = mcp_server.add_activity(ids["trip"], type="note", values={
            "title": "Example dated note", "when": "2031-05-03"})
        row = _row(out["id"])
        assert row.starts_at == "2031-05-03" and row.proposed_start is None
        mcp_server.update_activity(ids["trip"], ids["note"], values={"when": "2031-05-04"})
        row = _row(ids["note"])
        assert row.values["when"] == "2031-05-04" and row.proposed_start is None

    def test_add_item_to_timeline_proposes_the_events_own_date(as_owner):
        ids = as_owner
        out = mcp_server.add_item_to_timeline(ids["trip"], ids["item"])
        row = _row(out["id"])
        assert row.starts_at == "" and "when" not in row.values
        assert row.proposed_start == "2031-05-03T09:00"

    def test_file_saved_place_proposes_its_date(as_owner):
        ids = as_owner
        out = mcp_server.file_saved_place(ids["place"], ids["trip"], starts_at="2031-05-03T11:00")
        row = _row(out["id"])
        assert row.starts_at == "" and row.proposed_start == "2031-05-03T11:00"

    def test_there_is_no_lock_tool_and_the_instructions_say_so():
        names = {n for n in dir(mcp_server) if "lock" in n.lower()}
        assert not {n for n in names if callable(getattr(mcp_server, n))
                    and not n.startswith("_")}
        assert "lock it in" in mcp_server.INSTRUCTIONS

    def test_a_viewer_still_cannot_propose(world):
        token = mcp_server._caller_id.set(world["viewer"])
        try:
            with pytest.raises(mcp_server.ToolError, match="403"):
                mcp_server.update_activity(world["trip"], world["firm"],
                                           values={"when": f"{DAY}T15:00"})
            snap = mcp_server.get_trip(world["trip"])
            firm = next(a for a in snap["activities"] if a["id"] == world["firm"])
            assert firm["proposed_starts_at"] is None and firm["plan_status"] is None
        finally:
            mcp_server._caller_id.reset(token)
        assert _row(world["firm"]).proposed_start is None
