"""Run·dere — a capture onto a trip on another server (SPEC-14 §9, D-297).

**Only by the person's own hand.** Somebody else's server gets the item, so nothing here is
reached by matching, by "Log approved", by an assistant or by the API: app/scope.py's filing
rules leave linked trips out, app/committing.py refuses them, and approving one is refused
too (`waits`). The review page names the server and shows what goes there, and its button
comes here.

**What goes** is the item as a trip of one's own would get it, without its Source: the
email's subject or the page's address says more than the booking. The capture stays here,
with its raw file and its price.

**Once.** The request's id is made from the booking. What is asked is written down before
the host hears it (`commit_attempts`, D-19). A try with no answer stays open until the host
says what became of it, and is sent again as it was, however the capture was edited since;
what differs follows as a change. The page shows both before the click. A try that never had
a connection to go out on was not sent, and is over.

**All or nothing here.** The capture is marked logged after the host said yes, and until then
it is as it was, in review.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone

from sqlalchemy import or_
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app import db, link_client, linked_edits, linked_trips, scope
from app.linked_edits import NotSaved
from app.models import CommitAttempt, LinkedTrip, TravelItem, Trip, TripActivity, User

TARGET = "linked.activity"               # commit_attempts.target
GONE = 410                               # an attempt's status: made, and deleted there since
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


def cancels(item: TravelItem) -> bool:
    """Also where the person had corrected the booking, which makes its cancellation a
    conflict to look at and not a `supersede`: it must not be sent as a booking."""
    payload = (item.extraction or {}).get("payload") or {}
    return ((item.revision or {}).get("action") == "supersede"
            or payload.get("booking_status") == "cancelled")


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


def _attempts(session: Session, item: TravelItem) -> list[CommitAttempt]:
    """What was sent anywhere of the same booking, the latest last: of this capture and of
    other ones of the same person."""
    same = TravelItem.id == item.id
    if item.canonical_key:
        same = or_(same, (TravelItem.owner_id == item.owner_id) & (
            TravelItem.canonical_key == item.canonical_key))
    return session.query(CommitAttempt).join(
        TravelItem, TravelItem.id == CommitAttempt.item_id).filter(
        CommitAttempt.target == TARGET, same).order_by(CommitAttempt.id).all()


def _over(attempts: list[CommitAttempt], link_id: str) -> list[CommitAttempt]:
    return [a for a in attempts if (a.request_payload or {}).get("link_id") == link_id]


def unanswered(session: Session, item: TravelItem) -> CommitAttempt | None:
    """The try whose answer never came: it goes out again first, word for word, so the page
    shows it before the click."""
    trip = session.get(Trip, item.trip_id) if item.trip_id else None
    link = linked_trips.of(session, trip) if trip is not None else None
    return next((a for a in reversed(_over(_attempts(session, item), link.id))
                 if a.response_status is None), None) if link is not None else None


def sent_elsewhere(session: Session, item: TravelItem) -> bool:
    """Was the booking, or may it have been, sent over a link that is gone? After leaving and
    joining again nothing tells whether it is still there but the person."""
    live = {row[0] for row in session.query(LinkedTrip.id).filter(
        LinkedTrip.user_id == item.owner_id, LinkedTrip.trip_id.isnot(None))}
    tried = [a for a in _attempts(session, item) if a.response_status in (None, 200)
             and (a.request_payload or {}).get("link_id") not in live]
    # One that is still in the copy is known: a new invitation kept it.
    kept = {row[0] for row in session.query(TripActivity.id).filter(
        TripActivity.trip_id == item.trip_id, TripActivity.id.in_(
            {a.response_body for a in tried if a.response_status == 200}))} if tried else set()
    return any(a.response_body not in kept for a in tried)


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


def _answer(attempt_id: int, link_id: str, status: int, said: str) -> None:
    """Close the attempt, and any other with its request id: the host makes one item of them."""
    _answered(attempt_id, status, said)
    with db.SessionLocal() as s:
        asked = s.get(CommitAttempt, attempt_id).request_payload["body"]["id"]
        for a in s.query(CommitAttempt).filter(CommitAttempt.target == TARGET,
                                               CommitAttempt.response_status.is_(None)):
            sent = a.request_payload or {}
            if sent.get("link_id") == link_id and sent["body"]["id"] == asked:
                a.response_status, a.response_body = 409, linked_edits.REUSED
        s.commit()


def _add(session: Session, user, trip_id: str, link_id: str, item_id: str, host: str,
         change: linked_edits.Change, attempt_id: int | None = None) -> tuple[str, bool]:
    """(the item's id in the copy, is it as this request has it) once the host has it.
    `attempt_id`: an earlier try, sent again."""
    kept = [attempt_id]
    if attempt_id is None:
        change.before_asking = lambda body: kept.__setitem__(
            0, _write_down(item_id, trip_id, link_id, body))
    try:
        there, exact = linked_edits.send(session, user, trip_id, change), True
    except NotSaved as why:
        if kept[0] is None:
            raise
        if why.why == linked_edits.REUSED and why.there:
            there, exact = why.there, False      # another tab's, or another capture's
        elif why.why == linked_edits.REUSED and not why.gone:
            # A host that doesn't say which item: it stays open, and nothing is concluded.
            raise NotSaved(linked_edits.UNSURE, text=(
                f"An earlier try did reach {host}. Look at the trip to see whether the booking "
                "is on it.")) from None
        elif why.why in (linked_edits.REUSED, linked_edits.MISSING):
            _answer(kept[0], link_id, GONE, why.why)
            raise NotSaved(linked_edits.MISSING, text=(
                "This booking was on the trip, and somebody there deleted it since. To put it "
                "there again, send it once more.")) from None
        elif attempt_id is not None:
            # Only a yes says what became of the first try. It stays open, whatever this is.
            raise NotSaved(why.why, text=f"{why} An earlier try may still have reached "
                                         f"{host}.") from None
        elif why.unsure:
            raise
        else:
            _answered(kept[0], why.status, why.why)
            if why.why == linked_edits.UNSURE:
                raise NotSaved(why.why, text=f"{host} can't be reached, so nothing was sent. "
                                             "Try again later.") from None
            raise
    _answer(kept[0], link_id, 200, there)
    return there, exact


def _request_id(item: TravelItem, link_id: str, tried: list[CommitAttempt], here: set[str]) -> str:
    """One for each booking and link, so two captures of it sent at the same moment are one
    item there. Another once the item is known to be gone: the host never uses an id twice."""
    gone = {a.request_payload["body"]["id"] for a in tried if a.response_status == GONE
            or a.response_status == 200 and a.response_body not in here}
    booking = f"{link_id}|{item.canonical_key or item.id}|{len(gone)}"
    return f"capture-{hashlib.sha256(booking.encode()).hexdigest()[:48]}"


def send(session: Session, user, item_id: str, trip_id: str, first: int | None = None) -> None:
    """Send the capture to the trip the page showed, and mark it logged. NotSaved, told to
    the person, when it isn't there for certain; the capture is then as it was. `first`: the
    unanswered try the page showed. The caller has checked that the person themself is
    asking."""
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
    again = unanswered(session, item)
    if (again.id if again is not None else None) != first:
        raise NotSaved(linked_edits.STALE, text="An earlier try changed what sending does. "
                                                "Look below at what goes out now.")
    link, host = linked_trips.of(session, trip), host_of(session, item)
    kind, values = what(item)
    cancelled = cancels(item)
    here = {row[0] for row in session.query(TripActivity.id).filter_by(trip_id=trip.id)}
    tried = _over(every := _attempts(session, item), link.id)
    # Over an earlier link of this copy too: a new invitation keeps the copy and its items.
    there = next((a.response_body for a in reversed(every)
                  if a.response_status == 200 and a.response_body in here), None)
    link_id, people = link.id, _for(session, item, trip)
    request_id = _request_id(item, link_id, tried, here)
    if again is not None:
        there, _ = _add(session, user, trip_id, link_id, again.item_id, host,
                        linked_edits.Change(action="add", again=again.request_payload["body"]),
                        again.id)
    if there is None and cancelled:
        raise NotSaved(linked_edits.MISSING, text="This cancels a booking that isn't on that "
                                                  "trip from here, so nothing was sent.")
    operation = "update"
    if there is None:
        there, exact = _add(session, user, trip_id, link_id, item_id, host, linked_edits.Change(
            action="add", kind=kind, values=values, travelers=people, request_id=request_id))
        operation = "create" if exact else "update"
    if cancelled:                        # nothing is deleted through a link
        operation = "cancel"
        linked_edits.send(session, user, trip_id, linked_edits.Change(cancelled=True), there)
    elif operation == "update":
        # What others wrote in the fields a booking doesn't have stays, as it does here.
        now = session.get(TripActivity, there, populate_existing=True)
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
