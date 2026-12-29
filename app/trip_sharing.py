"""Sharing a trip for viewing: who is offered, and asking anyone else (D-285).

A trip's owner picks from the accounts they already know
(`scope.known_account_filter`). For anyone else they type an exact username or
email, which makes a request the other person accepts. Until then the request
gives them nothing.

**The owner must not learn whether an account exists.** So the row, the answer
and the pending list are the same for a real account, a made-up one, one that is
closed, and someone already on the trip; a declined request keeps showing as
waiting until it expires; and nothing is emailed, which would take longer for a
real account and send the owner's words to any address here. Which account the
text means is settled when it is typed, never later, so a request can't land on
someone who registers that name afterwards.

The typed text is only shown back to the trip's owner: never in a URL, a log line
or an account event. There are no MCP tools for any of this (owner, 2026-11-25).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import scope
from app.models import Trip, TripMember, TripShareRequest, TripTraveler, User

DAYS = 30                  # how long a request waits
MAX_LIVE = 25              # unexpired requests one person may have, cancelled ones included
ACCEPTED, DECLINED = "accepted", "declined"


class Refused(Exception):
    """Told to the owner. Never depends on whether an account exists."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def on_trip_ids(session: Session, trip) -> set[str]:
    """Accounts that already see the trip: its owner, travellers and viewers."""
    roster = session.query(TripTraveler.traveler_id).filter(TripTraveler.trip_id == trip.id,
                                                            scope.open_roster())
    ids = {u for (u,) in session.query(User.id).filter(User.traveler_id.in_(roster))}
    ids |= {u for (u,) in session.query(TripMember.user_id)
            .filter(TripMember.trip_id == trip.id)}
    return ids | ({trip.owner_id} if trip.owner_id else set())


def _offered(session: Session, user, trip):
    q = session.query(User).filter(scope.usable_account())
    # An admin gives an ownerless trip its people from the whole server, which
    # they administer; the apps pick its owner from the same list (YONDER-409).
    if trip.owner_id is None and scope.is_admin(user):
        return q
    return q.filter(scope.known_account_filter(session, user))


def choices(session: Session, user, trip) -> list[User]:
    """Who the owner can share with at once: their household first (SPEC-16 §4), then
    by username."""
    taken = on_trip_ids(session, trip)
    home = {uid for uid, _ in scope.household_people(session, user)}
    return sorted((u for u in _offered(session, user, trip).order_by(User.username).all()
                   if u.id not in taken), key=lambda u: u.id not in home)


def share(session: Session, user, trip, user_id: str) -> bool:
    """Give a known account view access. False when `user_id` isn't one the owner
    is offered, whatever the reason. Someone already on the trip: no change, except
    that a share the household made is the owner's own from then on."""
    if user_id in on_trip_ids(session, trip):
        by_hand(session, trip.id, user_id)
        session.commit()
        return True
    if (not user_id
            or _offered(session, user, trip).filter(User.id == user_id).first() is None):
        return False
    add_member(session, trip.id, user_id)
    session.commit()
    return True


def add_member(session: Session, trip_id: str, user_id: str, *,
               via_household: bool = False) -> None:
    """The one place a share is made. One made by hand outlasts the household's (D-300),
    whichever came first."""
    try:
        with session.begin_nested():
            session.add(TripMember(trip_id=trip_id, user_id=user_id,
                                   via_household=via_household))
    except IntegrityError:                # shared by another request meanwhile
        if not via_household:
            by_hand(session, trip_id, user_id)


def by_hand(session: Session, trip_id: str, user_id: str) -> None:
    """The owner wants this person to see the trip, in the household or not."""
    session.query(TripMember).filter(
        TripMember.trip_id == trip_id, TripMember.user_id == user_id,
        TripMember.via_household.is_(True)).update(
        {"via_household": False}, synchronize_session="fetch")


def match_account(session: Session, typed: str) -> User | None:
    """The account this text names exactly. An email wins over a username that
    looks like one, so nobody can take another person's requests by registering
    their address as a username."""
    by_email = (session.query(User)
                .filter(scope.usable_account(), func.lower(User.email) == typed.lower())
                .order_by(User.id).first())
    by_name = session.query(User).filter(scope.usable_account(), User.username == typed).first()
    return by_email or by_name


def request(session: Session, user, trip, typed: str) -> None:
    """Ask the person this text names, if there is one. Same row either way."""
    typed = (typed or "").strip()
    if not typed or len(typed) > 255 or not typed.isprintable():
        raise Refused("Type a username or an email address.")
    now = _now()
    # Expired ones no longer count, or stand in the way of asking again.
    session.query(TripShareRequest).filter(
        TripShareRequest.expires_at <= now,
        or_(TripShareRequest.requested_by == user.id, TripShareRequest.trip_id == trip.id)
    ).delete(synchronize_session=False)
    target = match_account(session, typed)
    target_id = target.id if target else None
    if target_id in on_trip_ids(session, trip) or target_id == user.id:
        target_id = None                  # nothing to ask; the owner sees no difference
    row = (session.query(TripShareRequest)
           .filter_by(trip_id=trip.id, typed=typed).one_or_none())
    if row is not None and row.cancelled_at is None and row.answer != ACCEPTED:
        session.commit()
        return                            # already waiting
    if row is None:
        live = (session.query(TripShareRequest)
                .filter(TripShareRequest.requested_by == user.id).count())
        if live >= MAX_LIVE:
            session.commit()
            raise Refused(f"You can have {MAX_LIVE} share requests at a time. "
                          f"Each one ends after {DAYS} days.")
        row = TripShareRequest(trip_id=trip.id, typed=typed)
    row.requested_by, row.user_id = user.id, target_id
    row.created_at, row.expires_at, row.cancelled_at = now, now + timedelta(days=DAYS), None
    # A "no" outlasts cancelling and asking again, or asking by email instead.
    row.answer = DECLINED if target_id and _declined(session, trip.id, target_id) else None
    try:
        with session.begin_nested():
            session.add(row)
    except IntegrityError:                # the same request, sent twice at once
        pass
    session.commit()


def _declined(session: Session, trip_id: str, user_id: str) -> bool:
    with session.no_autoflush:
        return (session.query(TripShareRequest)
                .filter_by(trip_id=trip_id, user_id=user_id, answer=DECLINED).count() > 0)


def waiting(session: Session, trip) -> list[TripShareRequest]:
    """The trip's requests as its owner sees them. A declined one still shows."""
    return (session.query(TripShareRequest)
            .filter(TripShareRequest.trip_id == trip.id,
                    TripShareRequest.cancelled_at.is_(None),
                    or_(TripShareRequest.answer.is_(None), TripShareRequest.answer == DECLINED),
                    TripShareRequest.expires_at > _now())
            .order_by(TripShareRequest.created_at, TripShareRequest.id).all())


def cancel(session: Session, trip, request_id: str) -> None:
    """The owner takes a request back. The row stays until it expires, so that
    asking again doesn't undo a "no" (or the limit)."""
    session.query(TripShareRequest).filter(
        TripShareRequest.id == request_id, TripShareRequest.trip_id == trip.id,
        TripShareRequest.cancelled_at.is_(None)).update(
        {"cancelled_at": _now()}, synchronize_session=False)
    session.commit()


# ------------------------------------------------------------------ the other person
def _open(session: Session, user, request_id: str | None = None):
    """(request, trip, requester) for each request this person can still answer:
    live, unanswered, and its sender still decides who sees the trip."""
    q = (session.query(TripShareRequest, Trip, User)
         .join(Trip, Trip.id == TripShareRequest.trip_id)
         .join(User, User.id == TripShareRequest.requested_by)
         .filter(TripShareRequest.user_id == user.id, TripShareRequest.answer.is_(None),
                 TripShareRequest.cancelled_at.is_(None),
                 TripShareRequest.expires_at > _now(), scope.usable_account())
         .order_by(TripShareRequest.created_at, TripShareRequest.id))
    if request_id is not None:
        q = q.filter(TripShareRequest.id == request_id).with_for_update(of=TripShareRequest)
    return [(r, t, by) for r, t, by in q.all() if scope.can_share_trip(by, t)]


def incoming(session: Session, user) -> list[dict]:
    """Trips others ask to share with this person: who, and the trip's name and
    dates. Nothing else about the trip until they accept."""
    if user is None:
        return []
    out, seen = [], set()
    for r, t, by in _open(session, user):
        if t.id in seen or user.id in on_trip_ids(session, t):
            continue                      # asked by name and by email, or on it since
        seen.add(t.id)
        out.append({"id": r.id, "from_username": by.username, "trip_name": t.name,
                    "start_date": t.start_date, "end_date": t.end_date,
                    "expires_at": r.expires_at})
    return out


def accept(session: Session, user, request_id: str) -> str | None:
    """Start viewing the trip. Returns its id, or None when there is no such
    request for this person any more. Accepting again is safe."""
    found = _open(session, user, request_id)
    if not found:
        done = (session.query(TripShareRequest)
                .filter_by(id=request_id, user_id=user.id, answer=ACCEPTED).one_or_none())
        return (done.trip_id if done and user.id in on_trip_ids(
            session, session.get(Trip, done.trip_id)) else None)
    row, trip, _ = found[0]
    row.answer = ACCEPTED
    if user.id in on_trip_ids(session, trip):
        by_hand(session, trip.id, user.id)
    else:
        add_member(session, trip.id, user.id)
    session.commit()
    return trip.id


def decline(session: Session, user, request_id: str) -> bool:
    """Say no, to every way the owner asked. They aren't told."""
    row = (session.query(TripShareRequest)
           .filter_by(id=request_id, user_id=user.id).one_or_none())
    if row is None or row.answer == ACCEPTED:
        return False
    session.query(TripShareRequest).filter(
        TripShareRequest.trip_id == row.trip_id, TripShareRequest.user_id == user.id,
        TripShareRequest.answer.is_(None)).update(
        {"answer": DECLINED}, synchronize_session=False)
    session.commit()
    return True


# ------------------------------------------------------------------ housekeeping
def drop_for_trip(session: Session, trip_id: str) -> None:
    """A trip that gets an owner starts with none of the admin's requests."""
    session.query(TripShareRequest).filter(TripShareRequest.trip_id == trip_id).delete(
        synchronize_session=False)


def expire_due(session: Session) -> int:
    n = (session.query(TripShareRequest).filter(TripShareRequest.expires_at <= _now())
         .delete(synchronize_session=False))
    session.commit()
    return n
