"""Who each timeline activity is for (4.1, migration 0025).

On a trip with several travellers, each activity can name the ones it belongs
to — two people on different flights, a hotel booked for part of the group.
The rule everything here keeps:

- **No rows = everyone on the trip.** That's the default, so a solo trip, a
  shared dinner or any pre-4.1 activity never needs tagging.
- **Only the trip's own travellers.** Ids not on the trip's roster are dropped,
  and choosing the whole roster is stored as "everyone" (no rows), so adding a
  traveller later includes them in the shared activities automatically.

Shared by the web routes, /api/v1 and the commit stage.
"""
from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy.orm import Session

from app.models import TripActivityTraveler, TripTraveler


def with_login(session: Session, traveler_ids: Iterable[int],
               trip_id: str | None = None) -> set[int]:
    """Which of these people can sign in: a Run·dere account is linked to them
    (User.traveler_id, D-112). The rest are guests. For people on a trip, pass it:
    someone whose account its owner hasn't agreed to is a guest there (SPEC-16 §6)."""
    from app.models import User
    ids = {int(t) for t in traveler_ids}
    if ids and trip_id is not None:
        ids -= {t for (t,) in session.query(TripTraveler.traveler_id).filter(
            TripTraveler.trip_id == trip_id, TripTraveler.awaiting_owner.is_(True))}
    if not ids:
        return set()
    return {row[0] for row in session.query(User.traveler_id)
            .filter(User.traveler_id.in_(ids)).all()}


def order_key(traveler_id, name: str, logins: set[int], me: int | None = None) -> tuple:
    """How every list of people is ordered (YONDER-428): you, then people with
    a login, then guests, each by name. The apps keep this order and can fold
    the guests away."""
    tid = int(traveler_id)
    return (0 if me is not None and tid == me else 1 if tid in logins else 2,
            (name or "").lower())


def roster_ids(session: Session, trip_id: str) -> list[int]:
    return [r.traveler_id for r in
            session.query(TripTraveler).filter(TripTraveler.trip_id == trip_id).all()]


def activity_map(session: Session, activity_ids: Iterable[str]) -> dict[str, list[int]]:
    """activity id -> the traveller ids it is tagged with (absent = everyone)."""
    ids = list(activity_ids)
    out: dict[str, list[int]] = {}
    if not ids:
        return out
    for row in (session.query(TripActivityTraveler)
                .filter(TripActivityTraveler.activity_id.in_(ids)).all()):
        out.setdefault(row.activity_id, []).append(row.traveler_id)
    for v in out.values():
        v.sort()
    return out


def normalize(chosen: Iterable[int | str], roster: Iterable[int]) -> list[int]:
    """The ids to store for a choice: roster members only; the whole roster
    (or nothing) means everyone, stored as []."""
    roster_set = set(roster)
    picked: set[int] = set()
    for c in chosen:
        try:
            tid = int(c)
        except (TypeError, ValueError):
            continue
        if tid in roster_set:
            picked.add(tid)
    if not picked or picked == roster_set:
        return []
    return sorted(picked)


def set_travelers(session: Session, activity_id: str, trip_id: str,
                  chosen: Iterable[int | str]) -> list[int]:
    """Replace an activity's tags with `chosen` (normalized). Returns what was
    stored ([] = everyone). Caller commits."""
    ids = normalize(chosen, roster_ids(session, trip_id))
    clear_activity(session, activity_id)
    for tid in ids:
        session.add(TripActivityTraveler(activity_id=activity_id, traveler_id=tid))
    session.flush()                 # sessions run with autoflush off (app/db.py)
    return ids


def clear_activity(session: Session, activity_id: str) -> None:
    session.query(TripActivityTraveler).filter(
        TripActivityTraveler.activity_id == activity_id).delete(synchronize_session=False)


def clear_activities(session: Session, activity_ids: Iterable[str]) -> None:
    ids = list(activity_ids)
    if ids:
        session.query(TripActivityTraveler).filter(
            TripActivityTraveler.activity_id.in_(ids)).delete(synchronize_session=False)


def remove_from_trip(session: Session, trip_id: str, traveler_id: int) -> None:
    """A traveller left the trip: drop their tags on its activities. An activity
    left with no tags then reads as everyone, which is the remaining roster."""
    from app.models import TripActivity
    act_ids = [a.id for a in session.query(TripActivity.id)
               .filter(TripActivity.trip_id == trip_id).all()]
    if act_ids:
        session.query(TripActivityTraveler).filter(
            TripActivityTraveler.activity_id.in_(act_ids),
            TripActivityTraveler.traveler_id == traveler_id,
        ).delete(synchronize_session=False)


# --------------------------------------------------------------------------- the trip roster
# Who's on the trip (TripTraveler), shared by the web's Who's-traveling section
# and /api/v1 (YONDER-404) so both add, quick-add and remove the same way.
# Being on the roster is access: a person with a linked account becomes an
# editor of the trip (scope._is_traveller, D-199). Callers check edit access
# on the trip first. Callers commit.

def roster_role(ident) -> str:
    """The roster role for a traveller: `self` only for the deployment's one
    kind=self person (D-35), everyone else a companion."""
    return "self" if ident.kind == "self" else "companion"


def add_to_roster(session: Session, trip_id: str, ident) -> bool:
    """Put an existing traveller on the trip. Idempotent: False when they were
    already on it."""
    if session.get(TripTraveler, {"trip_id": trip_id, "traveler_id": ident.id}) is not None:
        return False
    session.add(TripTraveler(trip_id=trip_id, traveler_id=ident.id, role=roster_role(ident),
                             awaiting_owner=_only_a_name(session, trip_id, ident.id)))
    session.flush()
    return True


def _only_a_name(session: Session, trip_id: str, traveler_id: int) -> bool:
    """Does the owner of this trip still know the person only as a name (SPEC-16
    §6)? True when, on the trips the owner can see, the person's account waits
    and is nowhere let in: a booking that names them, or picking them again,
    isn't agreeing to their account."""
    from app import scope
    from app.models import Trip, User
    owner_id = session.query(Trip.owner_id).filter(Trip.id == trip_id).scalar()
    owner = session.get(User, owner_id) if owner_id else None
    if owner is not None and owner.traveler_id == traveler_id:
        return False
    theirs = (scope.trip_filter(session, owner, support=False) if owner is not None
              else Trip.owner_id.is_(None))
    waits = [w for (w,) in session.query(TripTraveler.awaiting_owner)
             .join(Trip, Trip.id == TripTraveler.trip_id)
             .filter(theirs, TripTraveler.traveler_id == traveler_id)]
    return bool(waits) and all(waits)


def let_in(session: Session, trip_id: str, traveler_id: int, user_id: str) -> bool:
    """The trip's owner agrees to this account (the caller has checked that they
    are). False when it isn't the one linked, or nothing waits."""
    from app.models import User
    if session.query(User.id).filter(User.id == user_id,
                                     User.traveler_id == traveler_id).first() is None:
        return False
    return bool(session.query(TripTraveler).filter(
        TripTraveler.trip_id == trip_id, TripTraveler.traveler_id == traveler_id,
        TripTraveler.awaiting_owner.is_(True)).update(
        {"awaiting_owner": False}, synchronize_session="fetch"))


def quick_add_guest(session: Session, trip_id: str, name: str, user=None):
    """The trip's "+ Add new": a guest by name (§11.2). Mints a generic guest
    (D-100: a headcount placeholder, ignored by discovery and packing) unless
    someone of that name is among the people `user` can see (D-265), who is
    reused as they are; reusing never flips their `generic` flag. A new guest
    belongs to `user`. Returns the traveller, or None for a blank name."""
    from app import scope
    from app.models import TravelerIdentity
    label = (name or "").strip()
    if not label:
        return None
    ident = (session.query(TravelerIdentity)
             .filter(TravelerIdentity.display_name == label,
                     scope.traveler_filter(session, user, household=False))
             .order_by(TravelerIdentity.id).first())
    if ident is None:
        ident = TravelerIdentity(display_name=label, kind="guest", generic=True,
                                 owner_id=getattr(user, "id", None))
        session.add(ident)
        session.flush()               # need ident.id for the link
    add_to_roster(session, trip_id, ident)
    return ident


def remove_from_roster(session: Session, trip_id: str, traveler_id: int) -> bool:
    """Take a traveller off the trip and drop their activity tags. False when
    they weren't on it."""
    row = session.get(TripTraveler, {"trip_id": trip_id, "traveler_id": traveler_id})
    if row is None:
        return False
    session.delete(row)
    remove_from_trip(session, trip_id, traveler_id)
    session.flush()
    return True
