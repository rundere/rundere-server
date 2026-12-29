"""Run·dere — a capture onto a trip on another server (SPEC-14 §9, D-297).

**Only by the person's own hand.** Somebody else's server gets the item, so nothing here is
reached by matching, by "Log approved", by an assistant or by the API: app/scope.py's filing
rules leave linked trips out, app/committing.py refuses them, and approving one is refused
too (`waits`). The review page names the server and shows what goes there, and its button
comes here.

**What goes** is the item as a trip of one's own would get it, without its Source: the
email's subject or the page's address says more than the booking. The capture stays here,
with its raw file and its price.

**Once.** The request's id is made from the capture. What is asked is written down before
the host hears it (`commit_attempts`, D-19), and an attempt with no answer is sent again as
it was, however the capture was edited since; what differs follows as a change.

**All or nothing here.** The capture is marked logged after the host said yes, and until then
it is as it was, in review.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app import db, link_client, linked_edits, linked_trips, scope
from app.linked_edits import NotSaved
from app.models import CommitAttempt, TravelItem, Trip, TripActivity, User

TARGET = "linked.activity"               # commit_attempts.target
DONE = "yonder.activity"                 # what it is of the item's own targets


def _open(session: Session, user, trip, item) -> bool:
    """Theirs in both senses: their capture, and their copy of a trip that takes changes."""
    return (user is not None and item.owner_id == user.id
            and linked_edits.open_now(session, user, trip))


def choices(session: Session, user, item: TravelItem) -> list[tuple[Trip, str]]:
    """The linked trips this capture could go to, each with its server's address."""
    trips = session.query(Trip).filter(
        Trip.source == scope.LINKED, scope.trip_filter(session, user, support=False)).all()
    links = linked_trips.for_trips(session, trips)
    return [(t, link_client.host_name(links[t.id].host_url)) for t in trips
            if t.id in links and _open(session, user, t, item)]


def host_of(session: Session, item: TravelItem) -> str | None:
    """The server of the linked trip this capture is for, or None for a trip here."""
    trip = session.get(Trip, item.trip_id) if item.trip_id else None
    if not scope.is_linked(trip):
        return None
    link = linked_trips.of(session, trip)
    return link_client.host_name(link.host_url) if link is not None else "another server"


def _sent(item: TravelItem) -> bool:
    from app.committing import _done_targets
    return DONE in _done_targets(item)


def waits(session: Session, item: TravelItem) -> bool:
    """Is this capture for a linked trip and not sent? Then only `send` finishes it."""
    return host_of(session, item) is not None and not _sent(item)


def what(item: TravelItem) -> tuple[str, dict]:
    """(the item's type, its fields): what the other server is sent."""
    from app.committing import build_yonder_activity
    kind, values = build_yonder_activity((item.extraction or {}).get("payload") or {})
    values.pop("sourceLink", None)
    return kind, values


def _for(session: Session, item: TravelItem, trip) -> list[int] | None:
    """Who it is for, among the people of the copy. None: the host's way, everyone."""
    from app.trips import who
    roster = set(who.roster_ids(session, trip.id))
    owner = session.get(User, item.owner_id)
    me = {owner.traveler_id} & roster
    payload = (item.extraction or {}).get("payload") or {}
    if payload.get("item_type") == "flight":
        from app.committing import _booked_passengers
        from app.resolving import load_identities
        named = payload.get("travelers") or []
        booked = {int(i.id) for i in _booked_passengers(
            payload, load_identities(session, item.owner_id, scoped=True))}
        return sorted(me) if me and (not named or booked & me) else None
    return sorted(set((item.review or {}).get("traveler_ids") or []) & roster or me) or None


def _attempts(session: Session, item: TravelItem, trip_id: str) -> list[CommitAttempt]:
    """What was sent to this trip of the same booking, the latest last: of this capture and
    of earlier ones of the same person."""
    same = TravelItem.id == item.id
    if item.canonical_key:
        same = (TravelItem.owner_id == item.owner_id) & (
            TravelItem.canonical_key == item.canonical_key)
    rows = session.query(CommitAttempt).join(TravelItem, TravelItem.id == CommitAttempt.item_id
                                             ).filter(CommitAttempt.target == TARGET, same)
    return [a for a in rows.order_by(CommitAttempt.id)
            if (a.request_payload or {}).get("trip_id") == trip_id]


def sent_elsewhere(session: Session, item: TravelItem) -> bool:
    """Was it, or may it have been, sent over another link than the one its trip has now?
    After leaving and joining again nothing tells the two apart but the person."""
    trip = session.get(Trip, item.trip_id) if item.trip_id else None
    link = linked_trips.of(session, trip) if trip is not None else None
    return any(a.response_status in (None, 200)
               and (a.request_payload or {}).get("link_id") != (link.id if link else None)
               for a in session.query(CommitAttempt).filter_by(item_id=item.id, target=TARGET))


def batches_tried(session: Session, item_ids: list[str]) -> set[str]:
    """The captured batches of these items that another server was sent, or may have been."""
    ids = set(item_ids)
    return {batch for item, batch in session.query(TravelItem.id, TravelItem.batch_id).join(
        CommitAttempt, CommitAttempt.item_id == TravelItem.id).filter(
        CommitAttempt.target == TARGET) if item in ids}


def _write_down(item_id: str, trip_id: str, link_id: str, body: dict) -> int:
    with db.SessionLocal() as s:
        row = CommitAttempt(item_id=item_id, target=TARGET, operation=body["action"],
                            request_payload={"trip_id": trip_id, "link_id": link_id,
                                             "body": body})
        s.add(row)
        s.commit()
        return row.id


def _answered(attempt_id: int, status: int, said: str) -> None:
    with db.SessionLocal() as s:
        row = s.get(CommitAttempt, attempt_id)
        if row is not None:
            row.response_status, row.response_body = status, said
            s.commit()


class _Done(Exception):
    """Somebody finished it meanwhile: the same person, in another tab."""


def _add(session: Session, user, trip_id: str, link_id: str, item_id: str,
         change: linked_edits.Change, attempt_id: int | None = None) -> str:
    """The item's id in the copy, once the host has it."""
    kept = [attempt_id]
    if attempt_id is None:
        change.before_asking = lambda body: kept.__setitem__(
            0, _write_down(item_id, trip_id, link_id, body))
    try:
        there = linked_edits.send(session, user, trip_id, change)
    except NotSaved as why:
        # The other tab was first.
        if why.why == linked_edits.REUSED and _sent(session.get(
                TravelItem, item_id, populate_existing=True)):
            _answered(kept[0], why.status, why.why)
            raise _Done from None
        # Without an answer it may be there: the attempt stays open, to be sent again.
        if kept[0] is not None and why.why != linked_edits.UNSURE:
            _answered(kept[0], why.status, why.why)
        raise
    _answered(kept[0], 200, there)
    return there


def send(session: Session, user, item_id: str, trip_id: str) -> None:
    """`_send`, where being second in two tabs is as good as being first."""
    try:
        _send(session, user, item_id, trip_id)
    except _Done:
        pass


def _send(session: Session, user, item_id: str, trip_id: str) -> None:
    """Send the capture to the trip the page showed, and mark it logged. NotSaved, told to
    the person, when it isn't there for certain; the capture is then as it was. The caller
    has checked that the person themself is asking."""
    from app.review.routes import _reresolve
    item = session.get(TravelItem, item_id)
    trip = scope.linked_trip_or_none(session, user, trip_id)
    if item is None or trip is None or item.trip_id != trip.id:
        raise NotSaved(linked_edits.OFF, text="This item isn't for that trip any more. See "
                                              "below where it goes now.")
    if not _open(session, user, trip, item):
        raise NotSaved(linked_edits.OFF)
    if _sent(item):
        return
    if (item.status or {}).get("resolve") != "ok":
        _reresolve(session, item)
        session.refresh(item)
    if ((item.status or {}).get("resolve") != "ok"
            or DONE not in ((item.resolution or {}).get("targets") or [])):
        raise NotSaved(linked_edits.INVALID, text="It wasn't sent: it still needs a look. "
                                                  "See below.")
    link, host = linked_trips.of(session, trip), host_of(session, item)
    kind, values = what(item)
    cancelled = (item.revision or {}).get("action") == "supersede"
    tried = _attempts(session, item, trip.id)
    # Of an earlier capture of the booking too, or this one would be added beside it.
    unsure = [(a.id, a.item_id, a.request_payload["body"]) for a in reversed(tried)
              if a.response_status is None and a.request_payload.get("link_id") == link.id]
    here = {row[0] for row in session.query(TripActivity.id).filter_by(trip_id=trip.id)}
    there = next((a.response_body for a in reversed(tried)
                  if a.response_status == 200 and a.response_body in here), None)
    link_id, people = link.id, _for(session, item, trip)
    for n, (attempt_id, sent_for, body) in enumerate(unsure, 1):
        try:
            there = _add(session, user, trip_id, link_id, sent_for,
                         linked_edits.Change(action="add", again=body), attempt_id)
            break
        except NotSaved as why:
            # Two tabs sent it, not quite alike: the host has the other one's.
            if why.why != linked_edits.REUSED or n == len(unsure):
                raise
    if there is None and cancelled:
        raise NotSaved(linked_edits.MISSING, text="This cancels a booking that isn't on that "
                                                  "trip from here, so nothing was sent.")
    if there is None:
        operation, there = "create", _add(
            session, user, trip_id, link_id, item_id,
            linked_edits.Change(action="add", kind=kind, values=values, travelers=people,
                                request_id=f"capture-{item_id}"))
    elif cancelled:                      # nothing is deleted through a link
        operation = "cancel"
        linked_edits.send(session, user, trip_id, linked_edits.Change(cancelled=True), there)
    else:
        # What others wrote in the fields a booking doesn't have stays, as it does here.
        operation, now = "update", session.get(TripActivity, there, populate_existing=True)
        linked_edits.send(session, user, trip_id, linked_edits.Change(
            kind=kind, values={**(now.values or {}), **values}), there)
    _logged(session, item_id, there, operation, host)


def _logged(session: Session, item_id: str, there: str, operation: str, host: str) -> None:
    """Done, as far as this trip goes. What the person's own AirTrail or AdventureLog would
    get still waits for their approval, like any capture's."""
    from app.committing import _merge_results
    from app.review.routes import _is_logged
    now = datetime.now(timezone.utc).isoformat()
    item = session.get(TravelItem, item_id, populate_existing=True)
    if item is None:
        return
    before = item.commit or {}
    item.commit = {"committed_at": now, "dry_run": False, "results": _merge_results(
        [] if before.get("dry_run", True) else before.get("results") or [],
        [{"target": DONE, "operation": operation, "ok": True, "dry_run": False, "status": 200,
          "id": there, "hosted_on": host}])}
    if _is_logged(item):
        item.review = {**(item.review or {}), "required": False, "action_taken": "approved",
                       "resolved_at": now, "resolved_by": "review-ui"}
        flag_modified(item, "review")
    flag_modified(item, "commit")
    session.commit()
