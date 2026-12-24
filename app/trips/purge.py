"""Deleting a trip removes everything that only exists for that trip.

Tables link to trips by a plain indexed `trip_id` (no DB foreign keys — house
convention, and SQLite in tests wouldn't cascade anyway), so the delete has to
sweep each one explicitly. Two kinds of child:

- **Trip-only data — deleted:** the timeline (activities and who each is for),
  the traveller roster, sharing, Discover (runs, findings, items, excluded
  places), packing (plans and items), expenses with their shares (SPEC-10) and
  the files filed to it (documents, SPEC-8 D-196 — what was extracted stays).
- **Links to other servers — ended** (SPEC-14 §5.1): what is left names neither
  the trip nor the person, and tells their server to delete its copy.
- **A linked trip's own rows — deleted** (SPEC-14 §6): the people who came with it,
  which row of the host each of its rows was, and the link with its credential.
- **The person's own content — kept, unlinked:** captured booking emails and
  journal entries exist on their own, so they lose the trip link and stay in
  Review / the Journal, where they can be filed again.
"""
from __future__ import annotations

from sqlalchemy.orm import Session


def purge_trip(session: Session, trip, *, link_id: str | None = None) -> None:
    """Delete `trip` and its trip-only data; unlink captures and journal
    entries. The caller commits. `link_id`: a linked trip's own link, when its row is to
    stay (app/linked_trips.py)."""
    from app.models import (DiscoveryExclusion, DiscoveryFinding, DiscoveryItem,
                            DiscoveryRun, JournalEntry, PackingItem, PackingPlan,
                            SavedPlaceFiling, TravelItem, TripActivity, TripLink,
                            TripLinkEdit, TripMember, TripShareRequest, TripTraveler)
    from app import scope
    from app.trips import who

    tid = trip.id
    from app import documents, expenses as expenses_svc
    expenses_svc.purge_trip(session, tid)
    documents.purge_trip(session, tid)          # its files go at once (D-196)
    from app import trip_links
    trip_links.lock(session, tid)               # or an invitation could slip in after this
    trip_links.end(session, TripLink.trip_id == tid)
    if scope.is_linked(trip):                   # its people never wait for anybody
        from app import linked_trips
        linked_trips.forget_copy(session, trip, link_id)
    else:
        who.trip_going(session, tid)
    who.clear_activities(session, [a.id for a in session.query(TripActivity.id)
                                   .filter(TripActivity.trip_id == tid).all()])
    for model in (TripActivity, TripTraveler, TripMember, TripShareRequest,
                  DiscoveryItem, DiscoveryFinding, DiscoveryRun, DiscoveryExclusion,
                  PackingItem, PackingPlan, TripLinkEdit,
                  SavedPlaceFiling):                             # the places stay (D-212)
        session.query(model).filter(model.trip_id == tid).delete(synchronize_session=False)
    for model in (TravelItem, JournalEntry):
        session.query(model).filter(model.trip_id == tid).update(
            {"trip_id": None}, synchronize_session=False)
    session.delete(trip)


def purge_orphans(session: Session, *, execute: bool = False) -> dict[str, int]:
    """Clean up after trips deleted before purge_trip existed: the same
    trip-only rows whose trip is gone are deleted, captures and journal
    entries pointing at a missing trip are unlinked. Returns a count per table;
    changes nothing unless `execute` (the caller commits)."""
    from app.models import (DiscoveryExclusion, DiscoveryFinding, DiscoveryItem,
                            DiscoveryRun, JournalEntry, PackingItem, PackingPlan,
                            SavedPlaceFiling, TravelItem, Trip, TripActivity,
                            TripActivityTraveler, TripLink, TripLinkEdit, TripMember,
                            TripShareRequest, TripTraveler)

    live = session.query(Trip.id)
    counts: dict[str, int] = {}
    # By the activities that are left, not the ones that are gone: Postgres has
    # already cascaded those away with their trip (SQLite keeps them).
    live_acts = session.query(TripActivity.id).filter(TripActivity.trip_id.in_(live))
    tagged = session.query(TripActivityTraveler).filter(
        ~TripActivityTraveler.activity_id.in_(live_acts))
    counts["trip_activity_travelers"] = tagged.count()
    if execute and counts["trip_activity_travelers"]:
        tagged.delete(synchronize_session=False)
    for model in (TripActivity, TripTraveler, TripMember, TripShareRequest,
                  DiscoveryItem, DiscoveryFinding, DiscoveryRun, DiscoveryExclusion,
                  PackingItem, PackingPlan, TripLinkEdit, SavedPlaceFiling):
        q = session.query(model).filter(~model.trip_id.in_(live))
        counts[model.__tablename__] = q.count()
        if execute and counts[model.__tablename__]:
            q.delete(synchronize_session=False)
    # NULL (a link that already ended) is never "not in" the live ones.
    lost = TripLink.trip_id.isnot(None) & ~TripLink.trip_id.in_(live)
    counts["trip_links (ended)"] = session.query(TripLink).filter(lost).count()
    if execute and counts["trip_links (ended)"]:
        from app import trip_links
        trip_links.end(session, lost)
    from app import linked_trips
    counts["linked_trips"] = linked_trips.orphans(session, live, execute=execute)
    from app.models import TripExpense, TripExpenseShare
    gone_exp = [e for (e,) in session.query(TripExpense.id)
                .filter(~TripExpense.trip_id.in_(live)).all()]
    counts["trip_expense_shares"] = (
        session.query(TripExpenseShare)
        .filter(TripExpenseShare.expense_id.in_(gone_exp)).count() if gone_exp else 0)
    counts["trip_expenses"] = len(gone_exp)
    if execute and gone_exp:
        session.query(TripExpenseShare).filter(
            TripExpenseShare.expense_id.in_(gone_exp)).delete(synchronize_session=False)
        session.query(TripExpense).filter(
            TripExpense.id.in_(gone_exp)).delete(synchronize_session=False)
    for model in (TravelItem, JournalEntry):
        q = session.query(model).filter(model.trip_id.isnot(None),
                                        ~model.trip_id.in_(live))
        counts[f"{model.__tablename__} (unlinked)"] = q.count()
        if execute and counts[f"{model.__tablename__} (unlinked)"]:
            q.update({"trip_id": None}, synchronize_session=False)
    return counts
