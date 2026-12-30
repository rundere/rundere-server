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
from types import SimpleNamespace

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.models import RosterWait, TripActivityTraveler, TripTraveler


def with_login(session: Session, traveler_ids: Iterable[int],
               trip_id: str | None = None) -> set[int]:
    """Which of these people can sign in: a Run·dere account is linked to them
    (User.traveler_id, D-112). The rest are guests. For people on a trip, pass it:
    someone whose account its owner hasn't agreed to is a guest there (SPEC-16 §6)."""
    from app.models import User
    ids = {int(t) for t in traveler_ids}
    if ids and trip_id is not None:
        ids -= _waiting_on(session, trip_id)
    if not ids:
        return set()
    return {row[0] for row in session.query(User.traveler_id)
            .filter(User.traveler_id.in_(ids)).all()}


def _waiting_on(session: Session, trip_id: str) -> set[int]:
    return {t for (t,) in session.query(TripTraveler.traveler_id).filter(
        TripTraveler.trip_id == trip_id, TripTraveler.awaiting_owner.is_(True))}


def with_login_to_pick(session: Session, traveler_ids: Iterable[int],
                       owner_id: str | None) -> set[int]:
    """`with_login` for a list of people to put on a trip of `owner_id`'s: someone
    who would wait there is a guest in it too (SPEC-16 §6)."""
    ids = {int(t) for t in traveler_ids}
    return with_login(session, ids - waits_for(session, owner_id, ids))


def order_key(traveler_id, name: str, logins: set[int], me: int | None = None,
              household: set[int] | frozenset[int] = frozenset()) -> tuple:
    """How every list of people is ordered (YONDER-428): you, then in a picker your
    household (SPEC-16 §4), then people with a login, then guests, each by name. The
    apps keep this order and can fold the guests away."""
    tid = int(traveler_id)
    return (0 if me is not None and tid == me else 1 if tid in household
            else 2 if tid in logins else 3,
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


def _hold(session: Session, activity_ids: list[str]) -> None:
    """The items' own rows before their tags', the order everywhere. A change from another
    server holds the item and then writes its tags (app/link_edits.py); the other way round
    the two would wait for each other. SQLite has one writer and ignores this."""
    from app.models import TripActivity
    session.flush()
    session.query(TripActivity.id).filter(TripActivity.id.in_(activity_ids)).order_by(
        TripActivity.id).with_for_update().all()


def clear_activity(session: Session, activity_id: str) -> None:
    _hold(session, [activity_id])
    session.query(TripActivityTraveler).filter(
        TripActivityTraveler.activity_id == activity_id).delete(synchronize_session=False)


def clear_activities(session: Session, activity_ids: Iterable[str]) -> None:
    ids = list(activity_ids)
    if ids:
        _hold(session, ids)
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


# --------------------------------------------------------------------------- who did it
def author(traveler_id: int | None) -> str:
    """How `proposed_by` and `cancelled_by` name someone without an account here: a
    person on another server who changed a trip here, or one there on a linked trip's
    copy (SPEC-14 §9). Not a user id, so it matches no account. None: somebody, and it
    isn't known who, which isn't the same as the server's own suggestion."""
    return f"t:{'' if traveler_id is None else traveler_id}"


def author_names(session: Session, acts) -> dict[str, str]:
    """{`proposed_by`: the name a card shows}: a person's name as a traveller, else their
    username. Someone without an account is named only while they are on the trip."""
    from app.models import TravelerIdentity, User
    acts = [a for a in acts if a.proposed_by]
    if not acts:
        return {}
    ids = {a.proposed_by for a in acts}
    out = {u.id: name or u.username for u, name in session.query(
        User, TravelerIdentity.display_name).outerjoin(
        TravelerIdentity, TravelerIdentity.id == User.traveler_id).filter(User.id.in_(ids))}
    if any(i.startswith("t:") for i in ids):
        out.update((author(tid), name) for tid, name in session.query(
            TravelerIdentity.id, TravelerIdentity.display_name).join(
            TripTraveler, TripTraveler.traveler_id == TravelerIdentity.id).filter(
            TripTraveler.trip_id.in_({a.trip_id for a in acts})))
    return out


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
    from app.models import TravelerIdentity
    if session.get(TripTraveler, {"trip_id": trip_id, "traveler_id": ident.id}) is not None:
        return False
    # A manager may be linking an account to them this moment (SPEC-16 §6). Held,
    # the approval either comes later and finds this row, or came first and is
    # seen below. Only someone in a household can be approved.
    person = session.query(TravelerIdentity).filter(TravelerIdentity.id == ident.id)
    if person.with_entities(TravelerIdentity.household_id).scalar() is not None:
        person.update({"kind": TravelerIdentity.kind}, synchronize_session=False)
    row = TripTraveler(trip_id=trip_id, traveler_id=ident.id, role=roster_role(ident),
                       awaiting_owner=bool(waits_for(
                           session, _owner_of(session, trip_id), [ident.id])))
    session.add(row)
    session.flush()
    # Asked after the write, so an account moved off this traveller meanwhile
    # doesn't leave its yes for whoever is linked next.
    if (by is not None and by.traveler_id == ident.id and not row.awaiting_owner
            and _still_linked(session, by.id, ident.id)):
        row.prefs_yes_at = datetime.now(timezone.utc)
        session.flush()
    return True


def _owner_of(session: Session, trip_id: str) -> str | None:
    from app.models import Trip
    return session.query(Trip.owner_id).filter(Trip.id == trip_id).scalar()


NO_OWNER = ""                            # RosterWait.owner_id of the ownerless trips together


def waits_for(session: Session, owner_id: str | None, traveler_ids: Iterable[int]) -> set[int]:
    """Which of these people a trip's owner knows only as a name (SPEC-16 §6): they
    have an account the owner hasn't agreed to, so a new roster row waits for them
    too. A booking that names them, or picking them again, isn't agreeing.

    - Waiting on any trip of the owner's, or when taken off one (RosterWait).
    - Or on every trip of someone else's where the owner sees them.
    - Not when this owner approved the account themself (households.approve_link),
      unless that is in doubt (SPEC-17 §3.2).

    A trip the owner joined on another server says nothing either way: its host put
    them there (SPEC-14 §6.1)."""
    from app import scope
    from app.models import TravelerIdentity, Trip, User
    ids = {int(t) for t in traveler_ids}
    owner = session.get(User, owner_id) if owner_id else None
    if owner is not None:
        ids.discard(owner.traveler_id)
    if not ids:
        return set()
    session.flush()
    approved = (session.query(TravelerIdentity.id)
                .join(User, User.traveler_id == TravelerIdentity.id)
                .filter(TravelerIdentity.id.in_(ids), TravelerIdentity.brought_by.isnot(None),
                        TravelerIdentity.brought_by == owner_id))
    doubt = {t for (t,) in approved.filter(scope.in_doubt(session))}
    ids -= {t for (t,) in approved}
    rows = (session.query(TripTraveler.traveler_id, TripTraveler.awaiting_owner)
            .join(Trip, Trip.id == TripTraveler.trip_id)
            .filter(TripTraveler.traveler_id.in_(ids), scope.not_linked()))
    waits = {t for t, _ in rows.filter(TripTraveler.awaiting_owner.is_(True),
                                       Trip.owner_id == owner_id)}
    waits |= {t for (t,) in session.query(RosterWait.traveler_id).filter(
        RosterWait.owner_id == (owner_id or NO_OWNER), RosterWait.traveler_id.in_(ids))}
    waits |= doubt
    if owner is None:
        return waits
    seen = rows.add_columns(Trip.id).filter(
        scope.trip_filter(session, owner, support=False)).all()
    # Seeing them on a trip only the household shows says nothing for them (D-300).
    home = scope.household_trip_ids(session, owner)
    return waits | ({t for t, w, _ in seen if w}
                    - {t for t, w, trip_id in seen if not w and trip_id not in home})


def keep_waiting(session: Session, owner_id: str | None, traveler_ids: Iterable[int]) -> None:
    """Their roster rows on a trip of `owner_id`'s are going, and they waited there.
    Taking someone off and adding them again must not open the trip. With no owner
    it is an admin who hasn't agreed, for every trip that has none."""
    owner_id = owner_id or NO_OWNER
    for tid in sorted(set(traveler_ids)):
        if session.get(RosterWait, (owner_id, tid)) is None:
            try:
                with session.begin_nested():
                    session.add(RosterWait(owner_id=owner_id, traveler_id=tid))
            except IntegrityError:          # kept by another request just now
                pass


def owner_given(session: Session, owner_id: str) -> None:
    """An ownerless trip gets this owner. Whom no admin agreed to while it had none,
    they haven't either (as when a trip is handed on, app/account_purge.py)."""
    keep_waiting(session, owner_id, [t for (t,) in session.query(RosterWait.traveler_id)
                                     .filter(RosterWait.owner_id == NO_OWNER)])


def trip_going(session: Session, trip_id: str) -> None:
    """Before a trip's roster is deleted with it."""
    keep_waiting(session, _owner_of(session, trip_id), _waiting_on(session, trip_id))


def stop_waiting(session: Session, traveler_id: int) -> None:
    """No account is this traveller any more, so there is none to agree to."""
    from app.models import TravelerIdentity
    session.query(TravelerIdentity).filter(TravelerIdentity.id == traveler_id).update(
        {"brought_by": None, "brought_with": None, "brought_at": None},
        synchronize_session="fetch")
    session.query(TripTraveler).filter(TripTraveler.traveler_id == traveler_id).update(
        {"awaiting_owner": False}, synchronize_session="fetch")
    session.query(RosterWait).filter(RosterWait.traveler_id == traveler_id).delete(
        synchronize_session=False)


def let_in(session: Session, trip_id: str, traveler_id: int, user_id: str) -> bool:
    """The trip's owner agrees to this account (the caller has checked that they
    are). False when it isn't the one linked, or nothing waits."""
    from app.models import User
    if session.query(User.id).filter(User.id == user_id,
                                     User.traveler_id == traveler_id).first() is None:
        return False
    if not session.query(TripTraveler).filter(
            TripTraveler.trip_id == trip_id, TripTraveler.traveler_id == traveler_id,
            TripTraveler.awaiting_owner.is_(True)).update(
            {"awaiting_owner": False}, synchronize_session="fetch"):
        return False
    session.query(RosterWait).filter(
        RosterWait.owner_id == (_owner_of(session, trip_id) or NO_OWNER),
        RosterWait.traveler_id == traveler_id).delete(synchronize_session=False)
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

    def known():
        return (session.query(TravelerIdentity)
                .filter(TravelerIdentity.display_name == label,
                        scope.traveler_filter(session, user, household=False))
                .order_by(TravelerIdentity.id).first())
    ident = known()
    if ident is None:
        ident = TravelerIdentity(display_name=label, kind="guest", generic=True,
                                 owner_id=getattr(user, "id", None))
        try:
            with session.begin_nested():
                session.add(ident)    # need ident.id for the link
        except IntegrityError:        # added to another trip at this very moment
            ident = known()
            if ident is None:
                raise
    add_to_roster(session, trip_id, ident, by=by)        # their own name typed: themself
    return ident


def remove_from_roster(session: Session, trip_id: str, traveler_id: int) -> bool:
    """Take a traveller off the trip and drop their activity tags. False when
    they weren't on it."""
    from app import trip_links
    key = {"trip_id": trip_id, "traveler_id": traveler_id}
    if session.get(TripTraveler, key) is None:
        return False
    # The trip, its links, its items, their tags: the order in which a change from
    # another server takes them (app/link_edits.py). Someone may have been first.
    trip_links.lock(session, trip_id)
    row = session.get(TripTraveler, key, populate_existing=True)
    if row is None:
        return False
    if row.awaiting_owner:
        keep_waiting(session, _owner_of(session, trip_id), [traveler_id])
    session.delete(row)
    remove_from_trip(session, trip_id, traveler_id)
    # Off the roster is off the trip, on another server too (SPEC-14 §5.4).
    from app.models import TripLink
    trip_links.end(session, TripLink.trip_id == trip_id, TripLink.traveler_id == traveler_id)
    session.flush()
    return True


# --------------------------------------------------------------------------- whose preferences count
# D-289, amending D-251: being put on a trip by someone else isn't agreeing that
# your diet, allergies, budget and mobility shape it.

def _elsewhere(session: Session, trip_id: str) -> bool:
    """Is this the copy of a trip on another server (SPEC-14 §6.2)? That server plans it.
    Joining it here says nothing about preferences, there or here, so nobody on it is
    asked, counted or listed as missing, and there is no answer to give."""
    from app import scope
    from app.models import Trip
    return scope.is_linked(session.get(Trip, trip_id))


def closed(session: Session, trip_id: str, traveler_ids: Iterable[int]) -> set[int]:
    """Of these people, those without a login whom somebody brought into a household with
    only a password, and nobody has said was right (`scope.in_doubt`, SPEC-17 §3.2). What
    was entered for them is read on the trips of the account they were brought in with,
    and on nobody else's: adding them to one must not open what the household can't."""
    from app import scope
    from app.models import TravelerIdentity, Trip
    if not settings.auth_required:
        return set()
    owner = session.query(Trip.owner_id).filter(Trip.id == trip_id).scalar()
    return {i for (i,) in session.query(TravelerIdentity.id).filter(
        TravelerIdentity.id.in_(set(traveler_ids)), scope.in_doubt(session), scope.no_account(),
        sa.or_(TravelerIdentity.brought_by.is_(None),
               TravelerIdentity.brought_by != (owner or NO_OWNER)))}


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
      (`profile_user_id`): with the account unlinked, it still counts only
      where that person said yes, whichever trips the traveller joins later.
      Nor while it isn't sure who brought them into a household (`closed`).
    - A "no" on the row always wins: over a yes beside it, over a profile
      someone else saved since, and with no login left to take it back.
    - With sign-in off there is nobody to ask, so nobody is waited for or
      listed as missing. An earlier "no" still keeps that person out."""
    from app.models import TravelerIdentity
    rows = {r.traveler_id: r for r in
            session.query(TripTraveler).filter(TripTraveler.trip_id == trip_id).all()}
    if not rows or _elsewhere(session, trip_id):
        return [], []
    asking = settings.auth_required
    logins = with_login(session, rows) if asking else set()
    shut = closed(session, trip_id, rows)
    counted, left_out = [], []
    for ident in (session.query(TravelerIdentity)
                  .filter(TravelerIdentity.id.in_(rows), TravelerIdentity.generic.is_(False))
                  .order_by(TravelerIdentity.display_name).all()):
        row = rows[ident.id]
        needs_yes = asking and (ident.id in logins or ident.profile_user_id is not None)
        said_yes = row.prefs_yes_at is not None and not row.awaiting_owner   # SPEC-16 §6
        counts = row.prefs_no_at is None and ident.id not in shut and (said_yes or not needs_yes)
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
           if _can_be_asked(session, ident) and not _elsewhere(session, trip_id) else None)
    if row is None or row.awaiting_owner:      # not on the trip until let in (SPEC-16 §6)
        return None
    at = row.prefs_no_at or row.prefs_yes_at           # both set reads as no, everywhere
    return {"answer": None if at is None else "no" if row.prefs_no_at else "yes", "at": at}


def _still_linked(session: Session, user_id: str, traveler_id: int) -> bool:
    """Is this account this traveller, as committed now? Postgres holds the
    account's row until the caller commits, so linking (authn.link_traveller)
    waits; on SQLite a caller that has written already is the only writer."""
    from app.models import User
    return (session.query(User.id).filter(User.id == user_id, User.traveler_id == traveler_id)
            .with_for_update().first()) is not None


def answer(session: Session, trip_id: str, user, include: bool) -> bool:
    """Store the signed-in `user`'s own answer: never for a traveller named in a
    request. False when they aren't on the trip, or their account isn't that
    traveller any more: a late answer must not stand for whoever is linked
    since. Caller commits.

    One UPDATE sets both columns from the row as the database has it, never from
    what this session read: two answers at once can't leave a yes beside a no,
    and the last one stands. The same answer again keeps its time."""
    from app.models import TravelerIdentity, User
    ident = (session.get(TravelerIdentity, user.traveler_id)
             if user is not None and user.traveler_id is not None else None)
    if (not _can_be_asked(session, ident) or _elsewhere(session, trip_id)
            or not _still_linked(session, user.id, ident.id)):
        return False
    said, other = TripTraveler.prefs_yes_at, TripTraveler.prefs_no_at
    if not include:
        said, other = other, said
    now = sa.literal(datetime.now(timezone.utc), said.type)
    changed = session.execute(
        sa.update(TripTraveler)
        .where(TripTraveler.trip_id == trip_id, TripTraveler.traveler_id == ident.id,
               TripTraveler.awaiting_owner.is_(False),
               # Again in the statement itself: SQLite ignores the lock above.
               sa.exists().where(User.id == user.id, User.traveler_id == ident.id))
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
    from app import scope
    from app.models import Trip
    return {t for (t,) in session.query(TripTraveler.trip_id)
            .join(Trip, Trip.id == TripTraveler.trip_id).filter(scope.not_linked())
            .filter(TripTraveler.traveler_id == ident.id, TripTraveler.awaiting_owner.is_(False),
                    TripTraveler.prefs_yes_at.is_(None),
                    TripTraveler.prefs_no_at.is_(None))}


def _forget(session: Session, traveler_id: int, *columns: str) -> None:
    session.query(TripTraveler).filter(TripTraveler.traveler_id == traveler_id).update(
        dict.fromkeys(columns), synchronize_session="fetch")


# --------------------------------------------------------------------------- whose words they are
# D-294, from D-289: what a person entered about themself is that account's. A
# traveller remembers whose each part is (users.id), so a login that is unlinked
# leaves nothing for whoever looks after the traveller to read, and the same
# account finds it again. NULL: whoever looks after the traveller entered it, or
# two accounts from before 5.3 share the traveller and both see it.
#
# One mark per part, because saving one page replaces that page and nothing
# else: a home added by an admin must not delete the person's allergies, or
# uncover their nationality.
PARTS = {"preferences": "profile_user_id", "details": "details_user_id",
         "homes": "homes_user_id", "packing": "packing_user_id"}
_WORDS = {"preferences": "preferences", "details": "travel details",
          "homes": "homes", "packing": "packing answers"}
# The travel details. Not the name, which stays visible to everyone on a trip.
DETAILS = ("nationality", "base_currency", "timezone", "notes", "aliases", "airtrail_user_id")
ANYONE = object()                  # sign-in off: one person, who sees everything


def profile_hidden(ident, account, part: str = "preferences") -> bool:
    """Is this part of the traveller another account's than `account` (a user id;
    None for someone looking after the traveller; ANYONE)? Then it is shown to
    nobody but that account, and used for nobody else."""
    if account is ANYONE or ident is None:
        return False
    mark = getattr(ident, PARTS[part])
    return mark is not None and mark != account


def notice(ident, account, part: str) -> str | None:
    """Why a page or an answer is empty, and what saving does. It says the same
    whether or not that account had saved anything."""
    if not profile_hidden(ident, account, part):
        return None
    return (f"Another account kept the {_WORDS[part]} saved for this traveller. "
            "Anything it entered is that person's, so it isn't shown here. Saving "
            "replaces it, for good.")


def details(ident, account) -> SimpleNamespace:
    """The travel details as `account` may see and use them: blank when another
    account's. Every reader comes through here but one: `aliases` stay on the row
    for matching a booking's passenger names (resolving.load_identities), which
    shows them to nobody."""
    if ident is None or profile_hidden(ident, account, "details"):
        return SimpleNamespace(**{**dict.fromkeys(DETAILS), "aliases": []})
    return SimpleNamespace(**{f: getattr(ident, f) for f in DETAILS})


def clear_details(ident) -> None:
    for field in DETAILS:
        setattr(ident, field, [] if field == "aliases" else None)


def left_behind(session: Session, travelers: list, part: str) -> set[int]:
    """Of these travellers, whose `part` an account no longer linked to them kept.
    For what is shown of someone to the others on a trip, and for the server's own
    use of the `self` traveller, where no one account is asking."""
    if not settings.auth_required:
        return set()
    linked = _linked(session, [t.id for t in travelers])
    return {t.id for t in travelers if getattr(t, PARTS[part]) is not None
            and getattr(t, PARTS[part]) not in linked.get(t.id, ())}


def _linked(session: Session, traveler_ids: list[int]) -> dict[int, set[str]]:
    from app.models import User
    linked: dict[int, set[str]] = {}
    for tid, uid in (session.query(User.traveler_id, User.id)
                     .filter(User.traveler_id.in_(traveler_ids)).all()):
        linked.setdefault(tid, set()).add(uid)
    return linked


def profiles_that_count(session: Session, travelers: list) -> list:
    """Of the people who count on a trip, those whose saved profile may be read
    for it. Not someone whose traveller holds another account's profile: they
    said yes to sharing their own preferences, not that person's."""
    linked = _linked(session, [t.id for t in travelers])
    return [t for t in travelers if t.profile_user_id is None or t.id not in linked
            or t.profile_user_id in linked[t.id]]


def _accounts(session: Session, traveler_id: int, *, but: str) -> list[str]:
    from app.models import User
    return [u for (u,) in session.query(User.id)
            .filter(User.traveler_id == traveler_id, User.id != but)
            .order_by(User.created_at, User.id)]


def _keep_for(ident, user_id: str) -> None:
    for column in PARTS.values():
        if getattr(ident, column) is None:
            setattr(ident, column, user_id)


def login_added(session: Session, traveler_id: int | None, user_id: str) -> None:
    """The account `user_id` is linked to this traveller: an earlier yes may not
    be theirs, so they are asked. What was entered for the traveller is theirs
    from here, except a part that is another account's, and so is the traveller
    (D-265). A "no" stays until they change it: dropping it would let the next
    save by someone else turn it into a yes. Caller commits."""
    from app import households
    from app.models import TravelerIdentity
    if traveler_id is None:
        return
    _forget(session, traveler_id, "prefs_yes_at")
    session.flush()
    ident = session.get(TravelerIdentity, traveler_id, populate_existing=True)
    if ident is None:
        return
    _keep_for(ident, user_id)
    # A manager's yes was to the account linked then (SPEC-17 §3.2): it doesn't open
    # their trips to the next one. `households.approve_link` notes its own after this.
    ident.brought_by = ident.brought_with = ident.brought_at = None
    if not _accounts(session, traveler_id, but=user_id):
        households.give(session, ident, user_id)      # "Name (2)" if they have one


def stored(session: Session, ident, part: str):
    """The rows of a part (not "details", which are on the traveller itself). For the
    `self` traveller that includes those that name nobody, which are or were read as
    theirs: 0075 gave them to it, except an older profile beside one of its own, and a
    home saved before there was a `self` still has no traveller."""
    from app.models import DiscoveryProfile, HomeProfile, PackingProfile
    from app.resolving import self_traveler_id
    model = {"preferences": DiscoveryProfile, "homes": HomeProfile,
             "packing": PackingProfile}[part]
    whose = model.traveler_id == ident.id
    if ident.kind == "self" and ident.id == self_traveler_id(session):
        whose = sa.or_(whose, model.traveler_id.is_(None))
    return session.query(model).filter(whose)


def first_account(session: Session, traveler_id: int) -> None:
    """The server's first account is made, for this traveller. What was saved while
    nobody signed in, before there was a `self` to save it on, is that person's: a
    profile that names nobody is shown to no one from here on (D-294)."""
    from app.models import TravelerIdentity
    _name_the_unnamed(session, session.get(TravelerIdentity, traveler_id))


def _name_the_unnamed(session: Session, ident, parts=("homes", "packing", "preferences")) -> None:
    """Rows that name nobody were shown as this `self` traveller's: from here on they
    are, so they can't turn up as another's if an admin changes who `self` is. As 0075
    did: all the homes, and a profile only where it has none of its own."""
    if ident is None or ident.kind != "self":
        return
    for part in parts:
        rows = stored(session, ident, part).all()
        if part != "homes" and any(r.traveler_id is not None for r in rows):
            continue
        for r in rows if part == "homes" else sorted(rows, key=lambda r: r.created_at)[:1]:
            r.traveler_id = ident.id
    session.flush()


def start_over(session: Session, ident, account, part: str) -> None:
    """Call before saving a part: what another account kept there is deleted, so
    nothing of it is merged into, shown beside or compared with what is saved.
    Caller commits."""
    if not profile_hidden(ident, account, part):
        return
    if part == "details":
        clear_details(ident)
        return
    stored(session, ident, part).delete(synchronize_session="fetch")
    session.flush()


def profile_saved(session: Session, traveler_id: int | None, account,
                  part: str = "preferences") -> None:
    """A part was saved: it is `account`'s now, or with None whoever looks after
    the traveller entered it. Preferences then count as any guest's do, except on a
    trip where the person said no. With sign-in off (ANYONE) it is whose it was: no
    one account saved it, and what was there may still be in it. Caller commits."""
    from app.models import TravelerIdentity
    if account is ANYONE:
        return
    ident = session.get(TravelerIdentity, traveler_id) if traveler_id is not None else None
    if ident is None:
        return
    if account is not None and _accounts(session, traveler_id, but=account):
        account = None                        # a pair from before 5.3 shares it
    setattr(ident, PARTS[part], account)


def account_deleted(session: Session, traveler_id: int, user_id: str,
                    parts: Iterable[str] = tuple(PARTS)) -> None:
    """The account whose traveller this was, or whose `parts` it still held, is
    being deleted, and those parts with it. With nobody else linked only a name
    stays, an ordinary guest, and the answers go with the preferences they were
    about. Caller commits."""
    from app.models import TravelerIdentity, User
    others, parts = _accounts(session, traveler_id, but=user_id), set(parts)
    if not others and "preferences" in parts:
        _forget(session, traveler_id, "prefs_yes_at", "prefs_no_at")
        stop_waiting(session, traveler_id)
    elif not others and session.query(User.id).filter(
            User.id == user_id, User.traveler_id == traveler_id).count():
        # Another account's preferences stay, so their yes was to nothing, as when
        # they are unlinked: it must not start to count the other person's.
        _forget(session, traveler_id, "prefs_yes_at")
    ident = session.get(TravelerIdentity, traveler_id)
    if ident is not None:
        for part in parts:
            setattr(ident, PARTS[part], others[0] if len(others) == 1 else None)


def nobodys_words(session: Session, ident) -> None:
    """Everything entered for them is deleted and only a name stays: whose it was,
    and what was answered about it, go too. Caller commits."""
    _forget(session, ident.id, "prefs_yes_at", "prefs_no_at")
    clear_details(ident)
    for column in PARTS.values():
        setattr(ident, column, None)


def relinked(session: Session, user_id: str, old: int | None, new: int | None) -> None:
    """The existing account `user_id` moved from traveller `old` to `new`."""
    from app.models import TravelerIdentity
    if old == new:
        return
    session.flush()                           # sessions run with autoflush off
    ident = (session.get(TravelerIdentity, old, populate_existing=True)
             if old is not None else None)
    others = _accounts(session, old, but=user_id) if ident is not None else []
    if ident is not None and not others:
        if ident.profile_user_id not in (None, user_id):
            # They never saved their own over it, so their yes was to nothing:
            # with them gone it must not start to count the other person's.
            _forget(session, old, "prefs_yes_at")
        _keep_for(ident, user_id)             # however it came to be linked
        _name_the_unnamed(session, ident, ("homes",))
    if ident is not None and ident.owner_id == user_id:
        # They own the traveller while they are it (D-265). After that it is a pair's
        # other account's, or nobody's, which is the admins': not the ex-account's
        # to pick, bring into a household or be handed in an archive.
        if others:
            from app import households
            households.give(session, ident, others[0])
        else:
            ident.owner_id = None
        session.flush()
    login_added(session, new, user_id)
