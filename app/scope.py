"""Per-user visibility scoping (Yonder 4.0 Phase 2 — SPEC-4 D-119–D-121).

One module, used by the HTMX routes now and the /api/v1 layer in Phase 3, so the
two never disagree on who can see what.

Two ownership roots:
- **Trip** — visible if owned by the user, the user travels on it, or it's
  shared with them via a TripMember row.
- **TravelItem (capture)** — visible if owned by the user.

**Ownerless rows are closed (YONDER-186).** With auth on, a row with owner_id
NULL is visible to admins only — never to every signed-in user. NULL owners are
normal only in the auth-off single-user world; with auth on they're drift (a
code path that forgot the owner, or a pre-fix row), and an admin assigns them.

**Admins have no standing access to people's data (D-211).** To an admin, other
people's trips, captures and journals are like anyone else's: visible only where
the person invites them in (roster/share). The one exception is **support
access**, which the person grants (`User.share_with_admins`, until
`support_until`): while it's live an admin may VIEW the person's trips and Inbox
captures and batches, read-only, and never their journal. Admins edit only
ownerless rows, which nobody else can clean up. This is an in-app policy, not
encryption; the server operator can always read the database.

**A managed account's trips** (SPEC-16 §4.1, D-286): the managers of its household may
VIEW the trips it owns, and nothing else of its. `managed_owner_ids` is the one rule; a
trip it only travels on or was shown belongs to other people. Being an admin has no part
in it. Lists leave these trips out unless they are asked for.

**A linked trip** (SPEC-14 §6.2, D-272) is the copy of a trip on another server.
Only the person whose copy it is sees it: no roster place, share, household,
ownerless rule or support access opens one. Nobody edits, deletes or shares it here,
them included, and nothing is filed to it. Their role is `viewer`, or `traveller` when
the host takes their changes (§9): then the timeline's own routes send a change there
(`edits_through_host`), and every other check still refuses.
What they may do with it (leave, refresh, attach a journal entry) has checks of its
own. The test is the trip's `source`, asked before anything else, so a copy whose link
row is missing is still nobody's to change.

Every function is a **no-op with auth disabled** (`user is None`, the pre-4.0
single-user world), so wiring these in changes nothing until TX_AUTH_REQUIRED
is on. **With auth on, no user sees nothing** (YONDER-293): a route that skips
the sign-in gate (`/capture`, …) and asks on behalf of nobody gets an empty
answer, never everyone's data. It used to be read as "unrestricted" there.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import and_, false, func, not_, or_, select, true

from app.models import JournalEntry, TravelItem, Trip, TripMember, TripTraveler, User


def user_of(request):
    """The user the auth middleware resolved onto the request (or None)."""
    return getattr(getattr(request, "state", None), "user", None)


def snapshot(user):
    """A detached stand-in carrying just what the filters here read (id,
    is_admin) — for a background job that outlives the request's DB session,
    where touching the real User row would fail."""
    if user is None:
        return None
    from types import SimpleNamespace
    return SimpleNamespace(id=user.id, is_admin=bool(getattr(user, "is_admin", False)))


def unrestricted(user) -> bool:
    """True when scoping is a no-op: auth is off and nobody is signed in. With
    auth on, no user is NOT unrestricted: it sees nothing (fail closed,
    YONDER-293). Admins are NOT unrestricted since 4.1 — they see sharing
    users' data; see is_admin/sharing."""
    from app.config import settings
    return user is None and not settings.auth_required


def is_admin(user) -> bool:
    return bool(getattr(user, "is_admin", False))


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def support_live(owner) -> bool:
    """Has this person granted support access that hasn't ended (D-211)?"""
    if owner is None or not owner.share_with_admins:
        return False
    until = owner.support_until
    if until is None:
        return True
    if until.tzinfo is None:                       # SQLite hands back naive UTC
        until = until.replace(tzinfo=timezone.utc)
    return until > _utcnow()


def sharing_owner_ids():
    """SQL subquery of the users whose support access is live (D-211)."""
    now = _utcnow()
    return select(User.id).where(User.share_with_admins.is_(True),
                                 or_(User.support_until.is_(None), User.support_until > now))


def owner_shares(session, owner_id, loaded=None) -> bool:
    """May an admin VIEW this owner's data? Only under live support access
    (D-211). No owner: yes — admins own the cleanup of ownerless rows. An owner
    id with no account behind it is treated as ownerless."""
    if not owner_id:
        return True
    owner = (loaded.owners[owner_id] if loaded is not None and owner_id in loaded.owners
             else session.get(User, owner_id))
    return owner is None or support_live(owner)


def _admin_sees(session, user, owner_id, loaded=None) -> bool:
    """VIEW only: an admin reading an ownerless row, or one whose owner granted
    support access. Never grounds for an edit (D-211)."""
    return is_admin(user) and owner_shares(session, owner_id, loaded)


def _admin_edits(user, owner_id) -> bool:
    """The only rows an admin edits for being an admin: ownerless ones."""
    return is_admin(user) and not owner_id


def note_support_view(user, owner_id) -> None:
    """Log the first time each day an admin opens something of `owner_id`'s under
    support access (D-211), so the person can see who looked. The caller has
    decided the access is BY support access (not the admin's own row, a roster
    place or an explicit share)."""
    if user is not None and is_admin(user):
        _note_view(user, owner_id, "support_viewed")


def _note_view(user, owner_id, action: str) -> None:
    """Once a day for each person who looks. Written in its own session, because a
    read request never commits its own. Never raises."""
    if not owner_id:
        return
    try:
        from app.db import SessionLocal
        from app.models import AccountEvent
        start = _utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
        with SessionLocal() as s:
            seen = (s.query(AccountEvent.id)
                    .filter(AccountEvent.user_id == owner_id, AccountEvent.actor_id == user.id,
                            AccountEvent.action == action, AccountEvent.at >= start)
                    .first())
            if seen is None:
                s.add(AccountEvent(user_id=owner_id, actor_id=user.id, action=action))
                s.commit()
    except Exception:                              # logging must never block a read
        import logging
        logging.getLogger(__name__).exception("could not log a view")


def _trip_by_support(session, user, trip, loaded=None) -> bool:
    """Is support access the only reason `user` sees this trip?"""
    if (user is None or not is_admin(user) or not trip.owner_id or trip.owner_id == user.id
            or is_linked(trip)):
        return False
    return not (_is_traveller(session, user, trip, loaded)
                or _is_member(session, user, trip, loaded)
                or _looks_after(session, user, trip, loaded))


def seen_as_manager(session, user, trip, loaded=None) -> bool:
    """Does `user` see this trip only because they manage its owner's account
    (SPEC-16 §4.1)? Such a view is logged, and is for looking: no export of the trip,
    and nothing of the manager's own is attached to it."""
    return (user is not None and _looks_after(session, user, trip, loaded)
            and not _is_traveller(session, user, trip, loaded)
            and not _is_member(session, user, trip, loaded))


def managed_owner_name(session, user, trip, loaded=None) -> str | None:
    """Whose trip it is, for one in `seen_as_manager`: it is marked with their name."""
    if not seen_as_manager(session, user, trip, loaded):
        return None
    return session.query(User.username).filter(User.id == trip.owner_id).scalar()


def note_managed_list(user, trips, loaded) -> None:
    """A list that was asked to hold managed accounts' trips shows as much as opening one."""
    for owner_id in sorted({t.owner_id for t in trips if t.owner_id in loaded.managed}):
        _note_view(user, owner_id, "household_viewed")


def _note_trip_view(session, user, trip) -> None:
    if _trip_by_support(session, user, trip):
        note_support_view(user, trip.owner_id)
    elif seen_as_manager(session, user, trip):
        _note_view(user, trip.owner_id, "household_viewed")


# --------------------------------------------------------------------------- linked trips
LINKED = "linked"                 # Trip.source of a copy (SPEC-14 §6.1)


def is_linked(trip) -> bool:
    """Is this the copy of a trip on another server?"""
    return trip is not None and trip.source == LINKED


def not_linked():
    """`not is_linked`, for query(Trip)."""
    return Trip.source != LINKED


def _holds(user, trip) -> bool:
    """Is this linked copy the person's own?"""
    return user is not None and trip.owner_id is not None and trip.owner_id == user.id


def linked_trip_or_none(session, user, trip_id):
    """The person's own copy of a linked trip, for the few things they may do to one
    (leave it, refresh it). None for any other trip, theirs or not."""
    trip = session.get(Trip, trip_id)
    return trip if is_linked(trip) and _holds(user, trip) else None


def edits_through_host(session, user, trip, loaded=None) -> bool:
    """May this person change the timeline of a linked trip by asking its host (SPEC-14
    §9)? Its own rule, beside `can_edit_trip`, which stays False for every linked trip: a
    yes here is for app/linked_edits.py alone, and lets nobody write to the copy. For the
    person whose copy it is, as a traveller, once the host said it takes changes."""
    if not is_linked(trip) or not _holds(user, trip):
        return False
    if loaded is not None:
        return trip.id in loaded.through_host
    from app.models import LinkedTrip
    return session.query(LinkedTrip.id).filter(
        LinkedTrip.trip_id == trip.id, *_takes_changes(user)).first() is not None


def plans_here(session, user, trip) -> bool:
    """May this person research and pack for this trip? What they make is their own and stays
    here, so on a trip on another server its traveller may, and a viewer may not (D-297)."""
    return can_edit_trip(session, user, trip) or edits_through_host(session, user, trip)


def _takes_changes(user):
    from app.models import LinkedTrip
    return (LinkedTrip.user_id == user.id, LinkedTrip.role == "traveller",
            LinkedTrip.editing.is_(True))


def is_own_trip(user, trip) -> bool:
    """Does this trip belong to them on this server? Never a linked copy: that is
    somebody else's trip."""
    return not is_linked(trip) and _holds(user, trip)


def own_trips(user_id):
    """`is_own_trip`, for query(Trip)."""
    return and_(Trip.owner_id == user_id, not_linked())


def own_people():
    """For query(TravelerIdentity): people of this server, not the names a linked
    trip came with (SPEC-14 §6.1). In every query that offers, lists or matches a
    traveller."""
    from app.models import TravelerIdentity
    return TravelerIdentity.link_id.is_(None)


# Trip access is two-tier (D-122):
#   FULL (view + edit): owner, or a TRAVELLER on the trip who is a user
#     (implicit — being on the roster shares the trip in); admins only for an
#     ownerless trip.
#   VIEW-ONLY (read):  an explicit TripMember share for a NON-traveller, a manager of
#     the owner's managed account (D-286), or an admin under the owner's support
#     access (D-211).
_READ_METHODS = ("GET", "HEAD", "OPTIONS")


def _member_trip_ids(session, user, *, by_hand: bool = False) -> set[str]:
    """Trips explicitly shared with the user (view-only). `by_hand`: without those
    they see only because its owner shares with their household."""
    if user is None:
        return set()
    return {row[0] for row in session.query(TripMember.trip_id).filter(
        TripMember.user_id == user.id,
        _by_hand() if by_hand else open_shares(session)).all()}


def _by_hand():
    return TripMember.via_household.is_(False)


def open_shares(session):
    """The shares that open their trip, for query(TripMember): all of them, except that
    a household's automatic ones (D-300) wait while it isn't sure who let one of the two
    in (`unsure_members`): whoever would see the trip, or whoever owns it."""
    from app.models import HouseholdMember
    unsure = select(HouseholdMember.user_id).where(unsure_members(session))
    return or_(_by_hand(), and_(TripMember.user_id.notin_(unsure), TripMember.trip_id.notin_(
        select(Trip.id).where(Trip.owner_id.in_(unsure)))))


def household_trip_ids(session, user) -> set[str]:
    """Trips this person sees only because somebody in their household shares new ones
    (D-300). They are in the Trips list, and never the person's own next trip."""
    if user is None:
        return set()
    return {row[0] for row in session.query(TripMember.trip_id).filter(
        TripMember.user_id == user.id, not_(_by_hand()), open_shares(session))
        } - _roster_trip_ids(session, user)


def open_roster():
    """The roster rows that open their trip to the person's account, for
    query(TripTraveler). A place on a trip normally does (D-199). It doesn't while
    the trip's owner hasn't agreed to an account a household manager linked
    (SPEC-16 §6): that person is still only a name there."""
    return TripTraveler.awaiting_owner.is_(False)


def _roster_trip_ids(session, user) -> set[str]:
    """Trips the user is a TRAVELLER on (implicit full access)."""
    if user is None or getattr(user, "traveler_id", None) is None:
        return set()
    return {row[0] for row in session.query(TripTraveler.trip_id).filter(
        TripTraveler.traveler_id == user.traveler_id, open_roster()).all()}


class Loaded:
    """What `trip_role` looks up per trip, read once for a whole list of trips.
    Lists pass it as `loaded=`; the rules stay in the functions below, which
    only take their facts from here instead of asking again for each trip."""

    def __init__(self, session, user, trips):
        self.roster = _roster_trip_ids(session, user)
        self.member = _member_trip_ids(session, user)
        self.managed = managed_owner_ids(session, user)
        self.household = household_trip_ids(session, user)
        self.through_host = set()
        if user is not None and any(is_linked(t) for t in trips):
            from app.models import LinkedTrip
            self.through_host = {row[0] for row in session.query(LinkedTrip.trip_id).filter(
                *_takes_changes(user))}
        # The owners, for support access: only an admin's role depends on them.
        ids = {t.owner_id for t in trips if t.owner_id} if is_admin(user) else set()
        self.owners = dict.fromkeys(ids)            # None: no account behind the id
        if ids:
            self.owners.update((u.id, u) for u in session.query(User).filter(User.id.in_(ids)))


def _is_traveller(session, user, trip, loaded=None) -> bool:
    if user is None or getattr(user, "traveler_id", None) is None:
        return False
    if loaded is not None:
        return trip.id in loaded.roster
    return session.query(TripTraveler).filter(
        TripTraveler.trip_id == trip.id, TripTraveler.traveler_id == user.traveler_id,
        open_roster()).count() > 0


def _is_member(session, user, trip, loaded=None) -> bool:
    if loaded is not None:
        return trip.id in loaded.member
    return session.query(TripMember).filter(
        TripMember.trip_id == trip.id, TripMember.user_id == user.id,
        open_shares(session)).count() > 0


def _looks_after(session, user, trip, loaded=None) -> bool:
    """Does this person manage the account that owns the trip? Never a linked copy."""
    if user is None or not trip.owner_id or is_linked(trip):
        return False
    return trip.owner_id in (loaded.managed if loaded is not None
                             else managed_owner_ids(session, user))


# --------------------------------------------------------------------------- trips
def trip_filter(session, user, *, support: bool = True, managed: bool = False):
    """A predicate for `session.query(Trip).filter(...)` — VIEW visibility (own +
    traveller-on-roster + explicitly-shared; admins also ownerless trips and those
    of people with live support access, D-211). `true()` when unrestricted.

    `support=False` is an admin's own LIST (D-267): trips seen only through
    support access stay out of it unless the admin asks for them, though each
    one still opens.

    `managed=True` adds the trips of the accounts this person manages (D-286). They
    are in no list unless somebody asks, though each one still opens.

    A linked trip is in it for the person whose copy it is, and nobody else."""
    if unrestricted(user):
        return true()
    if user is None:
        return false()
    others = []
    if is_admin(user):
        others.append(Trip.owner_id.is_(None))
        if support:
            others.append(Trip.owner_id.in_(sharing_owner_ids()))
    if managed:
        others.append(Trip.owner_id.in_(managed_owner_ids(session, user)))
    extra = _member_trip_ids(session, user) | _roster_trip_ids(session, user)
    if extra:
        others.append(Trip.id.in_(extra))
    own = Trip.owner_id == user.id
    return or_(own, and_(not_linked(), or_(*others))) if others else own


def filing_trip_filter(session, user):
    """Trips a user's captures can be FILED into (4.1): their own and ones they
    travel on — never someone else's just because the user is an admin, and not
    view-only shares. Ownerless trips: admins only. Every trip with auth off.
    Never a linked trip: what was filed there would be lost at its next refresh
    (SPEC-14 §6.2)."""
    if unrestricted(user):
        return not_linked()
    if user is None:
        return false()
    cond = Trip.owner_id == user.id
    if is_admin(user):
        cond = or_(cond, Trip.owner_id.is_(None))
    roster = _roster_trip_ids(session, user)
    return and_(not_linked(), or_(cond, Trip.id.in_(roster)) if roster else cond)


def travel_filter(session, user):
    """The trips a person is going on, for what follows their next one (D-259): those
    they could file into, and the linked trips they joined."""
    fileable = filing_trip_filter(session, user)
    if user is None:
        return true() if unrestricted(user) else fileable
    return or_(fileable, and_(Trip.source == LINKED, Trip.owner_id == user.id))


def _own_trip_ids(session, user) -> set[str]:
    """Trips of this server the user owns, is shared or travels on; never by support
    access, and never a linked trip, whose people nobody here knows by it. Nor one they
    see only through their household: nobody picked them for it, so it introduces them
    to nobody, and its people aren't theirs to match or be offered (D-288, D-300)."""
    ids = _member_trip_ids(session, user, by_hand=True) | _roster_trip_ids(session, user)
    mine = Trip.owner_id == user.id
    return {row[0] for row in session.query(Trip.id).filter(
        not_linked(), or_(mine, Trip.id.in_(ids)) if ids else mine)}


def _trip_people(session, trips) -> set[str]:
    """The accounts that own these trips or are shared them by hand."""
    people = ({row[0] for row in session.query(Trip.owner_id).filter(Trip.id.in_(trips))}
              | {row[0] for row in session.query(TripMember.user_id)
                 .filter(TripMember.trip_id.in_(trips), _by_hand())})
    people.discard(None)
    return people


# A household (SPEC-16, D-280) opens nothing by itself. All it does here is make
# its members people each other know, by name and username.
def usable_account():
    """Accounts that count, for query(User): open, and not waiting to be deleted."""
    return User.is_active.is_(True) & User.deletion_due_at.is_(None)


def household_of(session, user):
    """This person's membership (HouseholdMember: household and role), or None.
    A closed account, or one waiting to be deleted, has none."""
    from app.models import HouseholdMember
    if user is None:
        return None
    return (session.query(HouseholdMember).join(User, User.id == HouseholdMember.user_id)
            .filter(User.id == user.id, usable_account()).one_or_none())


def acting_managers(session):
    """The managers whose powers count now, for query(HouseholdMember). The one
    place that decides it (SPEC-17 §3.2, D-287).

    One made with only somebody's password waits once a second step stands between
    that password and the household. When the person proves one, that is marked
    ("paused"); while the server requires one, it goes by when they were made. They
    stay a member and can do nothing a member can't, until it is confirmed
    (`households.confirm_manager`)."""
    from app import second_step
    from app.models import HouseholdMember
    made = func.coalesce(HouseholdMember.made_with, "")
    acts = and_(HouseholdMember.role == "manager", made != "paused")
    start = second_step.doubt_from(session)
    return acts if start is None else and_(acts, or_(_certain(), HouseholdMember.manager_at < start))


def sure_managers(session):
    """Managers no stolen password can have made, for query(HouseholdMember). Only
    they make another as sure, or a planted one would confirm the next."""
    from app import second_step
    from app.models import HouseholdMember
    if second_step.required(session):
        return acting_managers(session)
    return and_(HouseholdMember.role == "manager", _certain(),
                func.coalesce(HouseholdMember.made_with, "") != "paused")


def _certain():
    from app.models import HouseholdMember
    return or_(func.coalesce(HouseholdMember.made_with, "") == "step",
               func.coalesce(HouseholdMember.manager_by, "") == HouseholdMember.user_id)


def unsure_members(session):
    """Members let in with only somebody's password, when a second step stands in
    between now (as `acting_managers`), or by a manager who came to be that way: for
    query(HouseholdMember). They are members like any other, except that they get no
    automatic shares, and theirs open for nobody (D-300), until a manager says who they are
    (`households.confirm_member`). Never whoever started the household, or manages it
    for sure."""
    from app import second_step
    from app.models import HouseholdMember as M
    word = func.coalesce(M.joined_with, "")
    start = second_step.doubt_from(session)
    marked = word == "paused"
    if start is not None:
        marked = or_(marked, and_(word != "step", M.joined_at >= start))
    return and_(marked, not_(and_(M.role == "manager", _certain(),
                                  func.coalesce(M.made_with, "") != "paused")))


def in_doubt(session):
    """People a manager brought into a household, or gave a login, with only a
    password, when a second step stands in between now (as `acting_managers`): for
    query(TravelerIdentity). True until the account it was done with says so."""
    from app.models import TravelerIdentity as T
    return _doubted(session, T.brought_with, T.brought_at)


def _doubted(session, how, at):
    """Was something done with only a password, when a second step stands in between
    now? `how` and `at` are the columns that say how sure it is, and when."""
    from app import second_step
    marked = func.coalesce(how, "").in_(("paused", "refused"))
    start = second_step.doubt_from(session)
    return marked if start is None else or_(marked, and_(
        how.is_(None), at.isnot(None), at >= start))


MARKS = ("made", "entered", "released")          # of `AccountMark`, in the order they happen


def mark_in_doubt(session, *whats):
    """Accounts that a manager's password alone made, opened with a sign-in link, or
    released, for query(AccountMark). Managed or not by now: the mark is the account's."""
    from app.models import AccountMark as M
    return or_(*(_doubted(session, getattr(M, f"{w}_with"), getattr(M, f"{w}_at"))
                 for w in whats or MARKS))


def link_in_doubt(session):
    """A waiting sign-in link that only a password made, for query(AccountMark)."""
    from app.models import AccountMark as M
    return _doubted(session, M.link_with, M.link_at)


def account_waits(session, user_id) -> bool:
    """Can nobody sign in to this account until somebody has said it is right (SPEC-17
    §3.2)? Also while whoever made it waits: once released, an account can start a
    household and make others."""
    from app.models import AccountMark
    seen = set()
    while user_id and user_id not in seen:
        seen.add(user_id)
        mine = session.query(AccountMark.made_by).filter(AccountMark.user_id == user_id)
        if (mark := mine.first()) is None:
            return False
        if mine.filter(mark_in_doubt(session)).first() is not None:
            return True
        user_id = mark[0]
    return False


def looked_after(session, user) -> tuple[bool, bool]:
    """(is this a managed account, does it wait): asked for every credential
    (`second_step.passes`)."""
    from app.models import HouseholdMember
    return (session.query(HouseholdMember.user_id).filter(
        HouseholdMember.user_id == user.id, HouseholdMember.managed.is_(True)).first() is not None,
        account_waits(session, user.id))


def _viewable_owners():
    """Managed accounts whose own trips their managers may view, for query(User) joined
    to its HouseholdMember. Turned off by a manager still counts; waiting to be deleted
    doesn't, as for support access. An admin is never managed."""
    from app.models import HouseholdMember
    return and_(HouseholdMember.managed.is_(True), User.is_admin.is_(False),
                User.deletion_due_at.is_(None))


def managed_owner_ids(session, user) -> set[str]:
    """The accounts whose own trips this person may view for managing them (SPEC-16
    §4.1, D-286): the managed ones of the household they manage now. The one rule for
    the web, the API and MCP. It never looks at `is_admin` of who asks."""
    from app.models import HouseholdMember
    if not is_household_manager(session, user):
        return set()
    return {i for (i,) in session.query(User.id).join(
        HouseholdMember, HouseholdMember.user_id == User.id).filter(
        HouseholdMember.household_id == household_of(session, user).household_id,
        _viewable_owners())}


def managers_of(session, owner_id) -> list:
    """`managed_owner_ids` from the other side: the accounts that may view this one's
    trips for managing it, by username. Empty for one that isn't managed."""
    from app.models import HouseholdMember
    home = session.query(HouseholdMember.household_id).join(
        User, User.id == HouseholdMember.user_id).filter(
        User.id == owner_id, _viewable_owners()).scalar() if owner_id else None
    if home is None:
        return []
    return session.query(User).join(HouseholdMember, HouseholdMember.user_id == User.id).filter(
        HouseholdMember.household_id == home, acting_managers(session),
        usable_account()).order_by(User.username).all()


def is_household_manager(session, user) -> bool:
    """Do they manage their household, today? Never a server right, and never
    given by one: an admin's answer is the same as anyone's."""
    from app.models import HouseholdMember
    me = household_of(session, user)
    return me is not None and session.query(HouseholdMember.user_id).filter(
        HouseholdMember.user_id == me.user_id, acting_managers(session)).first() is not None


def household_people(session, user) -> list[tuple[str, int | None]]:
    """(account id, its traveller's id) for the others in this person's household.
    The members themselves only: nobody they travel with, and no traveller they
    made."""
    from app.models import HouseholdMember
    me = household_of(session, user)
    if me is None:
        return []
    return [(uid, tid) for uid, tid in
            session.query(User.id, User.traveler_id)
            .join(HouseholdMember, HouseholdMember.user_id == User.id)
            .filter(HouseholdMember.household_id == me.household_id,
                    User.id != user.id, usable_account())]


def household_travellers(session, user) -> set[int]:
    """The travellers a picker lists first (SPEC-16 §4): the household's accounts, and
    for its managers its people without a login."""
    from app.models import TravelerIdentity
    if user is None:
        return set()
    ids = {tid for _, tid in household_people(session, user) if tid is not None}
    return ids | {tid for (tid,) in session.query(TravelerIdentity.id).filter(
        managed_people(session, user))}


def managed_people(session, user):
    """The people without a login this person looks after (SPEC-16 §3), as a
    predicate for query(TravelerIdentity): those in the household they manage now.
    One in doubt (`in_doubt`) is only for the manager who brought them (SPEC-17 §3.2).
    Never the `self` traveller, whose homes and preferences are also the server's
    defaults."""
    from app.models import TravelerIdentity
    if not is_household_manager(session, user):
        return false()
    return and_(TravelerIdentity.household_id == household_of(session, user).household_id,
                TravelerIdentity.kind != "self", TravelerIdentity.generic.is_(False),
                or_(not_(in_doubt(session)),
                    func.coalesce(TravelerIdentity.brought_by, "") == user.id),
                no_account())


def no_account():
    """A traveller no account is linked to, open or closed."""
    from app.models import TravelerIdentity
    return TravelerIdentity.id.notin_(
        select(User.traveler_id).where(User.traveler_id.isnot(None)))


def acts_for_filter(session, user):
    """Whose profiles this person may open and change besides their own, for
    query(TravelerIdentity). The one rule for acting for someone, on the web and
    in the API:

    - **Never someone with an account** (D-211), nor a placeholder guest, who has
      no profile (D-100).
    - **Someone in a household:** its managers, and nobody else. An admin gets
      nothing there for being one (SPEC-16 §4).
    - **Anyone else:** an admin, among the people they can see or that belong to
      nobody (D-265)."""
    from app.models import TravelerIdentity
    if user is None:
        return false()
    may = managed_people(session, user)
    if is_admin(user):
        may = or_(may, and_(TravelerIdentity.household_id.is_(None),
                            or_(traveler_filter(session, user, household=False),
                                TravelerIdentity.owner_id.is_(None))))
    return and_(may, TravelerIdentity.generic.is_(False), own_people(), no_account())


def can_act_for(session, user, traveler_id: int) -> bool:
    """May this person open and change this traveller's profiles? Before a write,
    ask through `acting.hold`, which keeps the answer true until the commit."""
    from app.models import TravelerIdentity
    return session.query(TravelerIdentity.id).filter(
        TravelerIdentity.id == traveler_id, acts_for_filter(session, user)).first() is not None


def visible_traveler_ids(session, user, *, household: bool = True,
                         accounts: bool = False) -> set[int] | None:
    """The travellers this person may see and pick (D-265), or None meaning
    "all" (auth off). Yourself; the travellers on trips you own, are shared
    or travel on (the guests on them, and through them the users you travel
    with); the owners and sharers of those trips; the travellers you created;
    the accounts in your household, and for its managers the people without a
    login in it (SPEC-16 §4). Admins get the same rule here: their pickers don't list
    everyone's people. The admin Travellers page lists all (D-124).

    `household=False` is for matching a name nobody picked (a booking's
    passenger, a guest typed by name). Being matched puts someone on a trip, and
    a person on it can edit it (D-199), so a household member is only ever added
    by being picked.

    `accounts=True` leaves out someone seen only where they are still just a name
    (`open_roster`), for deciding whose ACCOUNT this person knows."""
    if unrestricted(user):
        return None
    if user is None:
        return set()
    from app.models import TravelerIdentity
    ids: set[int] = set()
    if getattr(user, "traveler_id", None) is not None:
        ids.add(user.traveler_id)
    trips = _own_trip_ids(session, user)
    if trips:
        ids |= {row[0] for row in session.query(TripTraveler.traveler_id)
                .filter(TripTraveler.trip_id.in_(trips),
                        open_roster() if accounts else true())}
        people = _trip_people(session, trips)
        if people:
            ids |= {row[0] for row in session.query(User.traveler_id)
                    .filter(User.id.in_(people), User.traveler_id.isnot(None))}
    ids |= {row[0] for row in session.query(TravelerIdentity.id)
            .filter(TravelerIdentity.owner_id == user.id, own_people())}
    if household:
        ids |= household_travellers(session, user)
    return ids


def traveler_filter(session, user, *, household: bool = True):
    """`visible_traveler_ids` as a predicate for query(TravelerIdentity)."""
    from app.models import TravelerIdentity
    ids = visible_traveler_ids(session, user, household=household)
    if ids is None:
        return own_people()
    return TravelerIdentity.id.in_(ids) if ids else false()


def known_account_filter(session, user):
    """The accounts this person may be offered (D-285), for query(User): those
    whose traveller they can see (D-265), those that own or view a trip with
    them, whose usernames its Sharing panel already shows, and the others in their
    household (SPEC-16 §4). An account with no traveller is only ever known the
    last two ways. Not for auth off, where
    nothing is shared."""
    if user is None:
        return false()
    trips = _own_trip_ids(session, user)
    people = _trip_people(session, trips) if trips else set()
    people |= {uid for uid, _ in household_people(session, user)}
    seen = visible_traveler_ids(session, user, accounts=True) or set()
    return or_(User.id.in_(people), User.traveler_id.in_(seen))


def visible_trip_ids(session, user) -> set[str] | None:
    """The set of VIEW-visible trip ids, or None meaning "all" (unrestricted) —
    for scoping child tables by trip_id without a join."""
    if unrestricted(user):
        return None
    return {row[0] for row in session.query(Trip.id).filter(trip_filter(session, user)).all()}


def can_view_trip(session, user, trip) -> bool:
    if trip is None:
        return False
    if unrestricted(user):
        return True
    if user is None:
        return False
    if is_linked(trip):
        return _holds(user, trip)
    if trip.owner_id is not None and trip.owner_id == user.id:
        return True
    if _admin_sees(session, user, trip.owner_id):         # ownerless, or support access
        return True
    return (_is_traveller(session, user, trip) or _is_member(session, user, trip)
            or _looks_after(session, user, trip))


def can_edit_trip(session, user, trip, loaded=None) -> bool:
    """Full access: owner/traveller, or an admin for an ownerless trip. Explicit
    (non-traveller) shares and support access are view-only, so NOT editors
    (D-122, D-211). A demo server edits nothing (D-198): every edit check, and
    the API's `can_edit`, follows from this one answer. Nobody edits a linked trip
    (SPEC-14 §6.2)."""
    if trip is None or is_linked(trip):
        return False
    from app import demo
    if demo.read_only():
        return False
    if unrestricted(user):
        return True
    if user is None:
        return False
    if trip.owner_id is not None and trip.owner_id == user.id:
        return True
    if _admin_edits(user, trip.owner_id):                 # ownerless only (D-211)
        return True
    return _is_traveller(session, user, trip, loaded)


def trip_role(session, user, trip, loaded=None) -> str | None:
    """The caller's tier on a trip (D-199, YONDER-185), for the API's `my_role`
    and the web's view-only page. owner | traveller | admin | viewer, or None
    without access. owner/traveller/admin are exactly the editors
    (`can_edit_trip`; admin = an ownerless trip); viewer is an explicit share for
    a non-traveller, a manager of the owner's managed account or an admin under
    support access, all view-only (D-122, D-286, D-211). Auth off: owner (the single user owns everything). A linked trip:
    viewer for the person whose copy it is, or traveller when its host takes their
    changes, and nothing for anyone else (SPEC-14 §6.2, §9)."""
    if trip is None:
        return None
    if is_linked(trip):
        if edits_through_host(session, user, trip, loaded):
            return "traveller"
        return "viewer" if can_view_trip(session, user, trip) else None
    if unrestricted(user):
        return "owner"
    if user is None:
        return None
    if trip.owner_id is not None and trip.owner_id == user.id:
        return "owner"
    if _is_traveller(session, user, trip, loaded):
        return "traveller"
    if _admin_edits(user, trip.owner_id):
        return "admin"
    if (_is_member(session, user, trip, loaded)
            or _looks_after(session, user, trip, loaded)
            or _admin_sees(session, user, trip.owner_id, loaded)):
        return "viewer"
    return None


def sees_proposals(session, user, trip, loaded=None) -> bool:
    """D-252 (SPEC-8 §16.2): the trip's editors — owner, traveller, admin for an
    ownerless trip — see and change proposals; a viewer (an explicit share,
    support access) never sees one. Decided by role rather than
    `can_edit_trip`, so a demo server's visitors, who may edit nothing (D-198),
    still see the demo trips' timelines whole."""
    return trip_role(session, user, trip, loaded) in ("owner", "traveller", "admin")


def visible_activities(session, user, trip, acts=None, loaded=None) -> list:
    """The trip's timeline items this person may see (D-252). Every user-facing
    reader goes through here, so no path filters on its own: a viewer gets no
    pure proposal, and a firm item with a pending proposal shows at its firm
    time. `acts` lets a caller pass items it has already loaded."""
    from app.trips import proposals
    if acts is None:
        from app.models import TripActivity
        acts = session.query(TripActivity).filter(TripActivity.trip_id == trip.id).all()
    if sees_proposals(session, user, trip, loaded):
        return list(acts)
    return [a for a in acts if not proposals.is_pure_proposal(a)]


def can_manage_trip(session, user, trip) -> bool:
    """Delete the trip: its owner, or an admin for an ownerless trip (D-211).
    Narrower than `can_edit_trip`: a traveller edits but doesn't delete, the
    same rule as the API (YONDER-409). A demo server deletes nothing (D-198)."""
    from app import demo
    if demo.read_only():
        return False
    return trip_role(session, user, trip) in ("owner", "admin")


def can_share_trip(user, trip) -> bool:
    """Decide who sees the trip: its owner, or an admin for an ownerless trip
    (D-211). An admin who also travels on an ownerless trip still may."""
    if user is None or trip is None or is_linked(trip):
        return False
    return bool((trip.owner_id and trip.owner_id == user.id) or _admin_edits(user, trip.owner_id))


def has_manager(session, trip) -> bool:
    """Can somebody act for this trip today: sign in and take a share back? An
    ownerless one has the admins. One whose owner is deactivated, waiting to be
    deleted (D-242) or gone has nobody, so it isn't sent to other servers
    meanwhile (SPEC-14 §5.4). A linked trip's own host sends it, nobody else."""
    if is_linked(trip):
        return False
    if trip.owner_id is None:
        return True
    owner = session.get(User, trip.owner_id)
    return owner is not None and bool(owner.is_active) and owner.deletion_due_at is None


def linked_activities(session, trip, *, proposals_too: bool = False) -> list:
    """What someone on another server may see: what a viewer here sees, so no pure
    proposal (D-252). `proposals_too`: a traveller who edits the trip from there sees
    what a traveller here sees (SPEC-14 §9)."""
    from app.models import TripActivity
    from app.trips import proposals
    acts = session.query(TripActivity).filter(TripActivity.trip_id == trip.id).all()
    return [a for a in acts if proposals_too or not proposals.is_pure_proposal(a)]


# Back-compat alias — "access" means view.
can_access_trip = can_view_trip


def _refusal(session, user, trip, usual: str) -> str:
    """Why a write is refused, for a trip that looks editable on another screen."""
    if edits_through_host(session, user, trip):
        return ("this trip is on another server; from here you can add, change and cancel "
                "timeline items and make your own Discover research and packing list, and nothing "
                "else")
    return usual


def _own_hidden(session, user, trip) -> bool:
    return is_linked(trip) and not plans_here(session, user, trip)


def trip_or_none(session, request, trip_id, *, own: bool = False):
    """Drop-in for `session.get(Trip, trip_id)` that enforces access by HTTP
    method: a READ (GET/HEAD) needs view access; a WRITE (POST/DELETE/…) needs
    edit access. No view access → None (each route's `if trip is None` 404 path
    handles it, so existence never leaks). View-but-not-edit on a write → 403.
    `own`: it is about the person's own Discover or packing (`plans_here`), which someone
    who only views a linked trip can't open either, also what they made before."""
    trip = session.get(Trip, trip_id)
    if trip is None:
        return None
    user = user_of(request)
    if not can_view_trip(session, user, trip):
        return None
    method = getattr(request, "method", "GET").upper()
    if own and method in _READ_METHODS and _own_hidden(session, user, trip):
        return None
    if method not in _READ_METHODS and not (
            plans_here if own else can_edit_trip)(session, user, trip):
        from fastapi import HTTPException
        raise HTTPException(status_code=403, detail=_refusal(
            session, user, trip, "you have view-only access to this trip"))
    _note_trip_view(session, user, trip)
    return trip


def require_trip(session, user, trip_id, *, edit: bool = False, own: bool = False):
    """API-style guard: return the trip or raise 404 (never 403 for existence —
    a trip's existence must not leak by id-guessing). `edit=True` additionally
    requires edit access, raising 403 for a view-only share; `own` with it, as in
    `trip_or_none`."""
    from fastapi import HTTPException
    trip = session.get(Trip, trip_id)
    if trip is None or not can_view_trip(session, user, trip):
        raise HTTPException(status_code=404, detail="trip not found")
    if own and not edit and _own_hidden(session, user, trip):
        raise HTTPException(status_code=404, detail="trip not found")
    if edit and not (plans_here if own else can_edit_trip)(session, user, trip):
        raise HTTPException(status_code=403,
                            detail=_refusal(session, user, trip, "view-only access"))
    _note_trip_view(session, user, trip)
    return trip


# --------------------------------------------------------------------------- captures
def capture_filter(user, *, support: bool = True):
    """A predicate for `session.query(TravelItem).filter(...)`. `support=False`
    is an admin's own Inbox (D-267): other people's captures under support
    access stay out of it."""
    if unrestricted(user):
        return true()
    if user is None:
        return false()
    cond = TravelItem.owner_id == user.id
    if is_admin(user):
        cond = or_(cond, TravelItem.owner_id.is_(None))
        if support:
            cond = or_(cond, TravelItem.owner_id.in_(sharing_owner_ids()))
    return cond


def same_owner_filter(item):
    """The captures `item` may be matched or grouped with (D-270): its own
    owner's. A booking, a journey's dates or a trip another person's capture
    minted is never a reason to touch this one. Ownerless captures match each
    other. With sign-in off everything is one person's, whoever's key sent it."""
    from app.config import settings
    if not settings.auth_required:
        return true()
    if item.owner_id is None:
        return TravelItem.owner_id.is_(None)
    return TravelItem.owner_id == item.owner_id


def may_file_into(session, item, trip_id) -> bool:
    """Can this capture's owner still file into the trip it's linked to? Asked
    again when it's logged (D-270), because a link can outlive their place on
    the trip. True for an ownerless capture (admins only) and with sign-in off,
    but never into a linked trip."""
    from app.config import settings
    if is_linked(session.get(Trip, trip_id)):
        return False
    if not settings.auth_required or item.owner_id is None:
        return True
    owner = session.get(User, item.owner_id)
    return owner is not None and session.query(Trip.id).filter(
        Trip.id == trip_id, filing_trip_filter(session, owner)).first() is not None


def capture_edit_filter(user):
    """The captures a person may CHANGE in bulk (Process, Reprocess, Commit,
    filing): their own, and for an admin the ownerless ones. Never someone
    else's under support access, which is view-only (D-211)."""
    if unrestricted(user):
        return true()
    if user is None:
        return false()
    cond = TravelItem.owner_id == user.id
    if is_admin(user):
        cond = or_(cond, TravelItem.owner_id.is_(None))
    return cond


def batch_edit_filter(user):
    """IngestBatch counterpart of `capture_edit_filter`."""
    from app.models import IngestBatch
    if unrestricted(user):
        return true()
    if user is None:
        return false()
    cond = IngestBatch.user_id == user.id
    if is_admin(user):
        cond = or_(cond, IngestBatch.user_id.is_(None))
    return cond


def batch_filter(user, *, support: bool = True):
    """IngestBatch predicate, same rule as captures (a batch becomes captures)."""
    from app.models import IngestBatch
    if unrestricted(user):
        return true()
    if user is None:
        return false()
    cond = IngestBatch.user_id == user.id
    if is_admin(user):
        cond = or_(cond, IngestBatch.user_id.is_(None))
        if support:
            cond = or_(cond, IngestBatch.user_id.in_(sharing_owner_ids()))
    return cond


def can_access_capture(user, item) -> bool:
    """VIEW access to a capture: its owner, or an admin for an ownerless one or
    under the owner's support access (D-211). See `can_edit_capture` for writes."""
    if item is None:
        return False
    if unrestricted(user):
        return True
    if user is None:
        return False
    if item.owner_id is not None and item.owner_id == user.id:
        return True
    if is_admin(user):
        from sqlalchemy.orm import object_session
        session = object_session(item)
        return session is not None and owner_shares(session, item.owner_id)
    return False


def can_edit_capture(user, item) -> bool:
    """Write access to a capture (edit, approve, file, delete, reprocess): its
    owner, or an admin for an ownerless one. Support access is view-only (D-211);
    a demo server edits nothing (D-198)."""
    if item is None:
        return False
    return can_edit_capture_of(user, item.owner_id)


def can_edit_capture_of(user, owner_id) -> bool:
    """`can_edit_capture` from the capture's owner alone, for lists built from
    views rather than rows (the API's Inbox rows, YONDER-427)."""
    from app import demo
    if demo.read_only():
        return False
    if unrestricted(user):
        return True
    if user is None:
        return False
    if owner_id is not None and owner_id == user.id:
        return True
    return _admin_edits(user, owner_id)


def require_capture_edit(user, item) -> None:
    """Raise 403 when the caller may see `item` but not change it (D-211)."""
    if not can_edit_capture(user, item):
        from fastapi import HTTPException
        raise HTTPException(status_code=403, detail="you have view-only access to this capture")


def capture_or_none(session, request, item_id):
    """Drop-in for `session.get(TravelItem, item_id)` with an ownership check,
    by HTTP method like `trip_or_none`: a read needs view access, a write needs
    edit access (403 for view-only support access, D-211)."""
    item = session.get(TravelItem, item_id)
    user = user_of(request)
    if item is None or not can_access_capture(user, item):
        return None
    method = getattr(request, "method", "GET").upper()
    if method not in _READ_METHODS:
        require_capture_edit(user, item)
    if item.owner_id and user is not None and item.owner_id != user.id:
        note_support_view(user, item.owner_id)          # only support access gets here
    return item


def require_capture(session, user, item_id, *, edit: bool = False):
    """API-style guard: return the capture or raise 404 when the caller can't see
    it. `edit=True` also requires write access, raising 403 for view-only
    support access (D-211)."""
    from fastapi import HTTPException
    item = session.get(TravelItem, item_id)
    if item is None or not can_access_capture(user, item):
        raise HTTPException(status_code=404, detail="item not found")
    if edit:
        require_capture_edit(user, item)
    if item.owner_id and user is not None and item.owner_id != user.id:
        note_support_view(user, item.owner_id)
    return item


# --------------------------------------------------------------------------- journal
# A journal is PERSONAL (SPEC-6 D-134): visible to its author only, never
# trip-shared, and never to an admin, not even under support access (D-211).
# Unlike trips/captures there is deliberately NO "open" (NULL owner) tier for a
# normal user — a diary must not leak between users. An admin sees ownerless
# entries only, to clean them up. The auth-off single-user world (user is None)
# sees everything.
def journal_filter(user):
    """A predicate for `session.query(JournalEntry).filter(...)`."""
    if unrestricted(user):
        return true()
    if user is None:
        return false()
    cond = JournalEntry.owner_id == user.id
    if is_admin(user):
        cond = or_(cond, JournalEntry.owner_id.is_(None))
    return cond


def can_access_journal(user, entry) -> bool:
    if entry is None:
        return False
    if unrestricted(user):
        return True
    if user is None:
        return False
    if entry.owner_id == user.id:
        return True
    return _admin_edits(user, entry.owner_id)          # ownerless only (D-211)


def require_journal(session, user, entry_id):
    """API-style guard: return the entry or raise 404 (own + admin). Existence
    never leaks by id — a stranger's entry 404s exactly like a missing one."""
    from fastapi import HTTPException
    entry = session.get(JournalEntry, entry_id)
    if entry is None or not can_access_journal(user, entry):
        raise HTTPException(status_code=404, detail="journal entry not found")
    return entry


# --------------------------------------------------------------------------- packing inventory
# 5.0 (SPEC-5 §6.6, P15): a person's inventory, packing templates and bags are
# own-only, like the journal (D-134): what someone owns isn't part of a trip,
# so sharing a trip never shows it, and support access (D-211) doesn't reach
# it either. An admin sees ownerless rows only (pre-5.0 bags), to clean them
# up. Template lines carry no owner: reach them through their template.
def own_filter(model, user):
    """A predicate for `session.query(model).filter(...)` on a `user_id` table
    (InventoryItem, PackingTemplate, Bag)."""
    if unrestricted(user):
        return true()
    if user is None:
        return false()
    cond = model.user_id == user.id
    if is_admin(user):
        cond = or_(cond, model.user_id.is_(None))
    return cond


def can_access_own(user, row) -> bool:
    if row is None:
        return False
    if unrestricted(user):
        return True
    if user is None:
        return False
    if row.user_id == user.id:
        return True
    return _admin_edits(user, row.user_id)             # ownerless only (D-211)


def require_own(session, user, model, row_id):
    """API-style guard: return the row or raise 404. Someone else's row 404s
    exactly like a missing one, so ids don't leak."""
    from fastapi import HTTPException
    row = session.get(model, row_id)
    if row is None or not can_access_own(user, row):
        raise HTTPException(status_code=404, detail="not found")
    return row
