"""Sharing new trips with your household, to view (SPEC-16 §4, D-280, D-300).

A household opens no trip. A person can choose to share the trips they make from now
on with the people in it. The choice is theirs alone, is off until they make it, and
ends with their place in that household (`HouseholdMember.shares_since`).

**The shares are ordinary view-only ones, marked** (`TripMember.via_household`), so
`app/scope.py` has no other rule for them. They are written once, by `share_new`, right
after a trip is made, and nothing writes them again: that is why turning them off for a
trip lasts, and why neither joining nor turning this on shares anything older. A trip
that comes into being any other way (an import, a trip file, a joined trip, one handed
over) never reaches `share_new`.

**Everything that ends a membership ends them,** in both directions (`end`). A share the
owner also made by hand loses the mark (`trip_sharing.by_hand`), so it stays.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import not_
from sqlalchemy.orm import Session

from app import scope
from app.models import AccountEvent, Household, HouseholdMember, Trip, TripMember, User

log = logging.getLogger(__name__)
FROM_ARCHIVE = "archive"           # `source.ref` of a capture an import brought


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ------------------------------------------------------------------ the person's choice
def turn(session: Session, user, on: bool, *, end_shared: bool = False) -> None:
    """Turn it on or off. Off is about new trips; `end_shared` also takes back the ones
    shared so far."""
    from app import households
    households._hold_account(session, user.id)
    me = households._mine(session, user, manage=False)
    changed = on != (me.shares_since is not None)
    if on and changed:
        word = households._word(session, user)
        if word == households.PAUSED:          # they have a second step, and this isn't it
            raise households.Refused("Sign in with your second step first.")
        me.shares_since, me.shares_with = _now(), word
    elif not on:
        me.shares_since = me.shares_with = None
        if end_shared:
            _theirs(session, user.id).delete(synchronize_session=False)
    if changed:
        households._log(session, user.id, user.id,
                        "household_sharing_on" if on else "household_sharing_off")
    session.commit()
    if on and changed:
        households._tell(session, user.id, "New trips you make are now shared with everyone in "
                         "your household, to view.")


def _theirs(session: Session, owner_id: str):
    return session.query(TripMember).filter(
        TripMember.via_household.is_(True),
        TripMember.trip_id.in_(session.query(Trip.id).filter(Trip.owner_id == owner_id)))


def shared_count(session: Session, user) -> int:
    """How many of their trips the household sees now."""
    return _theirs(session, user.id).with_entities(TripMember.trip_id).distinct().count()


def for_page(session: Session, user, me: HouseholdMember | None) -> dict | None:
    """The Household page's section about it."""
    if me is None:
        return None
    return {"on": me.shares_since, "count": shared_count(session, user),
            "stopped": stopped(session, user, me) is not None}


def stopped(session: Session, user, me: HouseholdMember | None) -> datetime | None:
    """When proving their second step turned it off, in the last 30 days, and they
    haven't said anything since (`households.step_proven`)."""
    from app import households
    if me is None or me.shares_since is not None:
        return None
    last = session.query(AccountEvent).filter(
        AccountEvent.user_id == user.id, AccountEvent.at > _now() - timedelta(days=30),
        AccountEvent.action.in_((households.SHARING_PAUSED, "household_sharing_on",
                                 "household_sharing_off", "household_joined"))).order_by(
        AccountEvent.at.desc()).first()
    return last.at if last is not None and last.action == households.SHARING_PAUSED else None


# ------------------------------------------------------------------ a new trip
def over(start: str | None, end: str | None) -> bool:
    """Had it ended when it was made? A day's grace, for whoever is behind UTC."""
    last = end or start
    return bool(last) and last < (_now() - timedelta(days=1)).date().isoformat()


def share_new(session: Session, trip) -> None:
    """Share a trip its owner just made, if they chose to. Called after the commit that
    made it, in a transaction of its own: whoever makes a trip can hold accounts and
    people by then, and a household is held before people everywhere else. If this fails,
    the trip is there and nobody else sees it."""
    trip_id, owner_id = trip.id, trip.owner_id
    if owner_id is None:
        return
    try:
        _share(session, trip_id, owner_id)
        session.commit()
    except Exception as why:                   # never the reason a trip looks not saved
        session.rollback()
        log.warning("a new trip wasn't shared with the household (%s)", type(why).__name__)


def _share(session: Session, trip_id: str, owner_id: str) -> None:
    from app import trip_links, trip_sharing
    from app.trips import who
    home_id = session.query(HouseholdMember.household_id).filter(
        HouseholdMember.user_id == owner_id, HouseholdMember.shares_since.isnot(None)).scalar()
    if home_id is None:
        return
    # Held, so that leaving, closing and joining come before this or after it. A write,
    # as `households._lock`, but nothing here needs the whole session read afresh.
    held = session.query(Household).filter(Household.id == home_id).update(
        {"name": Household.name}, synchronize_session=False)
    if not held or not trip_links.lock(session, trip_id):
        return
    made = session.query(Trip.created_at, Trip.start_date, Trip.end_date).filter(
        Trip.id == trip_id, scope.own_trips(owner_id)).one_or_none()
    # Only what they chose before the trip was made, in the household they are in now.
    if made is None or over(made.start_date, made.end_date) or session.query(
            HouseholdMember.user_id).join(User, User.id == HouseholdMember.user_id).filter(
            HouseholdMember.user_id == owner_id, HouseholdMember.household_id == home_id,
            HouseholdMember.shares_since <= made.created_at,
            scope.usable_account()).first() is None:
        return
    people = session.query(User.id, User.traveler_id).join(
        HouseholdMember, HouseholdMember.user_id == User.id).filter(
        HouseholdMember.household_id == home_id, User.id != owner_id, scope.usable_account(),
        HouseholdMember.joined_at <= made.created_at,
        not_(scope.unsure_members(session))).order_by(User.id).all()
    # Someone on the trip already has more. A login the owner hasn't agreed to (§6)
    # doesn't get in this way either.
    there = trip_sharing.on_trip_ids(session, session.get(Trip, trip_id))
    wait = who.waits_for(session, owner_id, [t for _, t in people if t is not None])
    for user_id, traveler_id in people:
        if user_id not in there and traveler_id not in wait:
            trip_sharing.add_member(session, trip_id, user_id, via_household=True)


def off_for_trip(session: Session, trip) -> None:
    """Take the household's shares off this trip. Nothing puts them back."""
    session.query(TripMember).filter(
        TripMember.trip_id == trip.id, TripMember.via_household.is_(True)).delete(
        synchronize_session=False)
    session.commit()


def marked(session: Session, user, trip) -> set[str]:
    """Who sees this trip because its owner shares with their household. Only for the
    owner and the household: to anyone else on the trip it would tell who is in one
    (§5), so to them these are viewers like the others."""
    ids = {u for (u,) in session.query(TripMember.user_id).filter(
        TripMember.trip_id == trip.id, TripMember.via_household.is_(True))}
    if not ids or user is None:
        return set()
    if trip.owner_id == user.id or trip.owner_id in {
            u for u, _ in scope.household_people(session, user)}:
        return ids
    return set()


def waiting(session: Session, trip) -> set[str]:
    """Whose automatic share doesn't open the trip yet (`scope.open_shares`). To anyone
    outside the household they simply don't see it."""
    return {u for (u,) in session.query(TripMember.user_id).filter(
        TripMember.trip_id == trip.id, not_(scope.open_shares(session)))}


# ------------------------------------------------------------------ the end of it
def end(session: Session, user_id: str) -> None:
    """Someone is out of the household, or their account is closed: what they shared
    with it, and what it shared with them. Nothing else. The caller holds the
    household and commits."""
    session.flush()
    _theirs(session, user_id).delete(synchronize_session=False)
    session.query(TripMember).filter(
        TripMember.user_id == user_id, TripMember.via_household.is_(True)).delete(
        synchronize_session=False)


def account_closed(session: Session, user_id: str) -> None:
    """An account is turned off, or starts its 7 days to deletion. They keep their
    place in the household, but not their choice: opened again, it shares nothing until
    they say so again. The caller holds the account and commits."""
    from app import households
    home_id = session.query(HouseholdMember.household_id).filter(
        HouseholdMember.user_id == user_id).scalar()
    if home_id is not None and households._lock(session, home_id):
        session.query(HouseholdMember).filter(HouseholdMember.user_id == user_id).update(
            {"shares_since": None, "shares_with": None}, synchronize_session="fetch")
    end(session, user_id)
