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
from datetime import datetime, timezone

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.config import settings
from app.models import TripActivityTraveler, TripTraveler


def with_login(session: Session, traveler_ids: Iterable[int]) -> set[int]:
    """Which of these people can sign in: a Run·dere account is linked to them
    (User.traveler_id, D-112). The rest are guests."""
    from app.models import User
    ids = {int(t) for t in traveler_ids}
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


def add_to_roster(session: Session, trip_id: str, ident, *, by=None) -> bool:
    """Put an existing traveller on the trip. Idempotent: False when they were
    already on it, and then nothing about them changes.

    `by` is the account doing it. Someone who puts themself on a trip agrees
    that their preferences count there (D-289); anyone else is asked. A caller
    that doesn't know who is acting leaves `by` out, so the person is asked."""
    if session.get(TripTraveler, {"trip_id": trip_id, "traveler_id": ident.id}) is not None:
        return False
    themself = by is not None and by.traveler_id is not None and by.traveler_id == ident.id
    session.add(TripTraveler(trip_id=trip_id, traveler_id=ident.id, role=roster_role(ident),
                             prefs_yes_at=datetime.now(timezone.utc) if themself else None))
    session.flush()
    return True


def quick_add_guest(session: Session, trip_id: str, name: str, user=None, *, by=None):
    """The trip's "+ Add new": a guest by name (§11.2). Mints a generic guest
    (D-100: a headcount placeholder, ignored by discovery and packing) unless
    someone of that name is among the people `user` can see (D-265), who is
    reused as they are; reusing never flips their `generic` flag. A new guest
    belongs to `user`. `by` as in `add_to_roster`. Returns the traveller, or None for a blank name."""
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
    add_to_roster(session, trip_id, ident, by=by)        # their own name typed: themself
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


# --------------------------------------------------------------------------- whose preferences count
# D-289, amending D-251: being put on a trip by someone else isn't agreeing that
# your diet, allergies, budget and mobility shape it.

def preference_split(session: Session, trip_id: str) -> tuple[list, list]:
    """(who counts, who doesn't) on a trip, each by name. The one place that
    decides whose preferences are read for anyone but themself.

    - A placeholder guest (D-100) is in neither: they have none.
    - With a login, whoever added them: counted only after their own yes. A
      "no" and no answer are the same here, so nothing built on this can tell
      them apart. A closed account still has its login, so closing one never
      makes its preferences count.
    - Without a login: counted, because whoever looks after them entered it.
      The exception is a profile that someone with a login used as their own
      (`profile_by_login`): with the account unlinked, it still counts only
      where that person said yes, whichever trips the traveller joins later.
    - A "no" on the row always wins: over a yes beside it, over a profile
      someone else saved since, and with no login left to take it back.
    - With sign-in off there is nobody to ask, so nobody is waited for or
      listed as missing. An earlier "no" still keeps that person out."""
    from app.models import TravelerIdentity
    rows = {r.traveler_id: r for r in
            session.query(TripTraveler).filter(TripTraveler.trip_id == trip_id).all()}
    if not rows:
        return [], []
    asking = settings.auth_required
    logins = with_login(session, rows) if asking else set()
    counted, left_out = [], []
    for ident in (session.query(TravelerIdentity)
                  .filter(TravelerIdentity.id.in_(rows), TravelerIdentity.generic.is_(False))
                  .order_by(TravelerIdentity.display_name).all()):
        row = rows[ident.id]
        needs_yes = asking and (ident.id in logins or ident.profile_by_login)
        counts = row.prefs_no_at is None and (row.prefs_yes_at is not None or not needs_yes)
        (counted if counts else left_out).append(ident)
    return counted, left_out if asking else []


def _can_be_asked(session: Session, ident) -> bool:
    """Someone real, with a login, on a server where people sign in."""
    return (settings.auth_required and ident is not None and not ident.generic
            and bool(with_login(session, [ident.id])))


def my_answer(session: Session, trip_id: str, ident) -> dict | None:
    """What this person answered on this trip: "yes", "no" or None for not yet,
    and when. None when there is nothing to ask them. For the person alone:
    never build it for someone else."""
    row = (session.get(TripTraveler, {"trip_id": trip_id, "traveler_id": ident.id})
           if _can_be_asked(session, ident) else None)
    if row is None:
        return None
    at = row.prefs_no_at or row.prefs_yes_at           # both set reads as no, everywhere
    return {"answer": None if at is None else "no" if row.prefs_no_at else "yes", "at": at}


def answer(session: Session, trip_id: str, ident, include: bool) -> bool:
    """Store this person's own answer. `ident` is the signed-in person's
    traveller, never one named in a request. False when they aren't on the trip.
    Caller commits.

    One UPDATE sets both columns from the row as the database has it, never from
    what this session read: two answers at once can't leave a yes beside a no,
    and the last one stands. The same answer again keeps its time."""
    if not _can_be_asked(session, ident):
        return False
    said, other = TripTraveler.prefs_yes_at, TripTraveler.prefs_no_at
    if not include:
        said, other = other, said
    now = sa.literal(datetime.now(timezone.utc), said.type)
    changed = session.execute(
        sa.update(TripTraveler)
        .where(TripTraveler.trip_id == trip_id, TripTraveler.traveler_id == ident.id)
        .values({said: sa.case((sa.and_(said.isnot(None), other.is_(None)), said), else_=now),
                 other: None})
        .execution_options(synchronize_session=False)).rowcount
    if not changed:
        return False
    session.get(TripTraveler, {"trip_id": trip_id, "traveler_id": ident.id},
                populate_existing=True)       # a copy read earlier is out of date now
    return True


def unanswered_trips(session: Session, ident) -> set[str]:
    """The trips this person hasn't answered on, for Home's question."""
    if not _can_be_asked(session, ident):
        return set()
    return {t for (t,) in session.query(TripTraveler.trip_id)
            .filter(TripTraveler.traveler_id == ident.id, TripTraveler.prefs_yes_at.is_(None),
                    TripTraveler.prefs_no_at.is_(None))}


def _forget(session: Session, traveler_id: int, *columns: str) -> None:
    session.query(TripTraveler).filter(TripTraveler.traveler_id == traveler_id).update(
        dict.fromkeys(columns), synchronize_session="fetch")


def _profile_by_login(session: Session, traveler_id: int, value: bool) -> None:
    from app.models import TravelerIdentity
    ident = session.get(TravelerIdentity, traveler_id)
    if ident is not None:
        ident.profile_by_login = value


def login_added(session: Session, traveler_id: int | None) -> None:
    """An account is linked to this traveller: an earlier yes may not be theirs,
    so they are asked, and the profile is theirs from here. A "no" stays until
    they change it: dropping it would let the next save by someone else turn it
    into a yes. Caller commits."""
    if traveler_id is not None:
        _forget(session, traveler_id, "prefs_yes_at")
        _profile_by_login(session, traveler_id, True)


def profile_saved(session: Session, traveler_id: int | None) -> None:
    """The discovery profile was saved. With no account linked, whoever looks
    after the traveller has now entered it, so it counts as any guest's does,
    except on a trip where the person said no. Caller commits."""
    session.flush()                           # sessions run with autoflush off
    if traveler_id is not None and not with_login(session, [traveler_id]):
        _profile_by_login(session, traveler_id, False)


def account_deleted(session: Session, traveler_id: int) -> None:
    """The person's account and profile are gone and only their name stays: an
    ordinary guest. Their answers go too, being theirs. Caller commits."""
    _forget(session, traveler_id, "prefs_yes_at", "prefs_no_at")
    _profile_by_login(session, traveler_id, False)


def relinked(session: Session, old: int | None, new: int | None) -> None:
    """An existing account's traveller changed from `old` to `new`."""
    if old != new:
        if old is not None:
            _profile_by_login(session, old, True)      # however it came to be linked
        login_added(session, new)
