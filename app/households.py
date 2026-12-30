"""Households: who is in one, who manages it, and invitations (SPEC-16, D-280).

A household groups accounts. It owns nothing and opens no trip. Its members are
people each other know (`scope.household_people`): their name and username can be
picked, no more. Being a manager gives no server rights, and being an admin gives
no rights here: nothing in this file looks at `is_admin`.

It can also hold people without a login, such as a child
(`traveler_identities.household_id`). Its managers look after them: who may is
`scope.can_act_for`, and the changes are under "people without a login" below.
And accounts a manager made and its managers look after (`managed`):
app/managed_accounts.py.

**The managers must not learn whether an account exists**, or that someone is in
another household. So an invitation by username or email works as a trip's share
request does (app/trip_sharing.py): the same row, answer and list for a real
account, a made-up one, a closed one and someone already in; a "no" keeps showing
as waiting; and nothing is emailed. For someone with no account there is a
one-time link. Its secret is shown once, kept only as a hash, and never put in a
log line, an account event or an address the server receives.

Every change takes the household's row first (`_lock`), so two managers stepping
down at once, or a yes and a cancel, run one after the other. The database keeps
one account in one household (`household_members`' primary key).
"""
from __future__ import annotations

import copy
import hashlib
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import authn, household_sharing, scope, trip_sharing
from app.auth import RateLimiter
from app.models import (AccountEvent, AccountMark, DiscoveryProfile, HomeProfile, Household,
                        HouseholdInvite, HouseholdMember, PackingProfile, RosterWait,
                        TravelerIdentity, Trip, TripTraveler, User)

DAYS = 7                   # how long an invitation waits (§6)
MAX_LIVE = 20              # unexpired invitations, cancelled and answered ones included
MAX_NAME = 80
MAX_PEOPLE = 20            # people without a login
MAX_PERSON_NAME = 128      # traveler_identities.display_name
MANAGER, MEMBER = "manager", "member"
ACCEPTED, DECLINED = "accepted", "declined"
COMMAND = "python -m app.cli household-manager <username>"
_NOBODY = "0" * 36          # an id no account has, so a made-up name costs the same queries


class Refused(Exception):
    """Told to the person. Never depends on whether another account exists."""


class NotFound(Exception):
    """Not theirs, or not there: the page answers 404 either way."""


class NotManager(Exception):
    """In the household, but only a manager does this: 403."""


_ALREADY = "You're already in a household. Leave it before you join another."
_LAST = "You're the only manager. Name another manager first, or close the household."
_BAD_LINK = "That link doesn't work any more. Ask for a new one."


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _hash(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def _log(session: Session, user_id: str, actor_id: str | None, action: str,
         detail: str | None = None) -> None:
    """In the log of the account it happened to. Never a name or what was typed:
    the row can outlive the other person's account."""
    session.add(AccountEvent(user_id=user_id, actor_id=actor_id, action=action,
                             detail=detail))


def _lock(session: Session, household_id: str) -> bool:
    """Hold the household until the transaction ends, and read everything afresh
    after it. A write, not SELECT … FOR UPDATE, so SQLite serialises too. False
    when it has been closed."""
    session.flush()                       # expire_all would drop what isn't written yet
    found = session.query(Household).filter(Household.id == household_id).update(
        {"name": Household.name}, synchronize_session=False)
    session.expire_all()
    return bool(found)


def _member(session: Session, user_id: str) -> HouseholdMember | None:
    return (session.query(HouseholdMember)
            .filter(HouseholdMember.user_id == user_id).one_or_none())


def _mine(session: Session, user, *, manage: bool = True) -> HouseholdMember:
    """The caller's membership, with the household locked."""
    found = scope.household_of(session, user)
    home_id = found.household_id if found is not None else None
    if home_id is None or not _lock(session, home_id):
        raise NotFound
    me = _member(session, user.id)
    if me is None or me.household_id != home_id:      # left meanwhile, or in another
        raise NotFound
    if manage and not scope.is_household_manager(session, user):
        raise NotManager
    return me


# --- what only a password did (SPEC-17 §3.2)
STEP, PAUSED, REFUSED = "step", "paused", "refused"
SHARING_PAUSED = "household_sharing_paused"


def _is(session: Session, member: HouseholdMember, rule) -> bool:
    session.flush()
    return session.query(HouseholdMember.user_id).filter(
        HouseholdMember.user_id == member.user_id, rule).first() is not None


def _word(session: Session, user) -> str | None:
    """How sure what this session does is. The caller holds the account, so a second
    step proven meanwhile is seen here, or sees what was done."""
    from app import second_step
    if second_step.proven_session(session, user, user.passed_second_step):
        return STEP
    return PAUSED if second_step.has_proven(session, user) else None


def _sure_word(session: Session, user, me: HouseholdMember) -> str | None:
    """`_word` for what decides who is in the household, or gets into an account. Never
    surer than who made this manager, or a planted one would make sure ones."""
    word = _word(session, user)
    return None if word == STEP and not _is(session, me, scope.sure_managers(session)) else word


def waits(session: Session, member: HouseholdMember) -> bool:
    return member.role == MANAGER and not _is(session, member, scope.acting_managers(session))


def _manages(session: Session, user, household_id: str) -> HouseholdMember | None:
    me = scope.household_of(session, user)
    return (me if me is not None and me.household_id == household_id and me.role == MANAGER
            else None)


def _settled(session: Session, member: HouseholdMember) -> bool:
    """A manager who acts, made longer ago than what a password did is doubted for (SPEC-17
    §3.2: 30 days). Nobody need be sure of them for their own doings to be theirs."""
    from app.second_step import IN_DOUBT
    return _is(session, member, and_(scope.acting_managers(session),
                                     HouseholdMember.manager_at < _now() - IN_DOUBT))


def responsible(session: Session, user_id: str | None, household_id: str | None, *,
                own: bool = False) -> str | None:
    """Who answers for what was done in this account's name in the household: the account
    itself, unless it is one of its managers and nobody is sure of it. Then whoever made
    it, and so on up, or a planted manager could vouch for the next. None: nobody is left.
    `own`: for all but making a manager, one made long ago (`_settled`) answers too, for
    what they did themself and never for what somebody they made did.

    An account that isn't a manager there any more was sure when it went: what an unsure
    one had made was handed on to whoever made that one (`_hand_up`)."""
    seen = set()
    while user_id and user_id not in seen:
        seen.add(user_id)
        them = _member(session, user_id)
        if (them is None or them.role != MANAGER or them.household_id != household_id
                or _is(session, them, scope.sure_managers(session))
                or (own and _settled(session, them))):
            return user_id
        user_id, own = them.manager_by, False
    return None


def may_answer(session: Session, user, by: str | None, household_id: str | None, *,
               any_manager: bool = True, own: bool = False) -> bool:
    """May this person say whether what was done in `by`'s name, with only a password, is
    right? The one place that decides it (SPEC-17 §3.2): for managers, members, people,
    logins and managed accounts. Whoever is `responsible`, also after they left; and with
    `any_manager`, whoever manages the household for sure."""
    me = _manages(session, user, household_id) if any_manager and household_id else None
    if me is not None and _is(session, me, scope.sure_managers(session)):
        return True
    return responsible(session, by, household_id, own=own) == user.id


def answers_for(session: Session, user, member: HouseholdMember) -> bool:
    """May this person say whether `member`, who waits, is really a manager?"""
    return (member.user_id != user.id and waits(session, member)
            and may_answer(session, user, member.manager_by, member.household_id))


def to_answer(session: Session, user) -> list[HouseholdMember]:
    """The managers who wait for this person's answer."""
    me = scope.household_of(session, user)
    # Where they made one, too, whom that one made in turn may be theirs to answer for.
    homes = [h for (h,) in session.query(HouseholdMember.household_id).filter(
        HouseholdMember.role == MANAGER, HouseholdMember.manager_by == user.id)]
    rows = session.query(HouseholdMember).filter(
        HouseholdMember.role == MANAGER,
        HouseholdMember.household_id.in_([*homes, me.household_id if me else _NOBODY]))
    return [m for m in rows if answers_for(session, user, m)]


def can_be_confirmed(session: Session, member: HouseholdMember) -> bool:
    """Is there anybody left who could answer for this manager who waits? If not, only
    whoever runs the server can (`by_operator`)."""
    ids = {m.user_id for m in _all(session, member.household_id)} | {
        responsible(session, member.manager_by, member.household_id)}
    return any(answers_for(session, u, member) for u in session.query(User).filter(
        User.id.in_(ids - {None}), scope.usable_account()))


def any_can_be_confirmed(session: Session, me: HouseholdMember) -> bool:
    return any(can_be_confirmed(session, m) for m in _all(session, me.household_id)
               if waits(session, m))


def logins_waiting(session: Session, user) -> list[dict]:
    """Logins this person approved that wait on trips of others: whose yes each waits
    for. By username only for accounts they know anyway (`scope.known_account_filter`)."""
    rows = (session.query(User.username, Trip.owner_id).distinct()
            .join(TravelerIdentity, TravelerIdentity.id == User.traveler_id)
            .join(TripTraveler, TripTraveler.traveler_id == TravelerIdentity.id)
            .join(Trip, Trip.id == TripTraveler.trip_id)
            .filter(TravelerIdentity.brought_by == user.id, TripTraveler.awaiting_owner.is_(True),
                    scope.not_linked(), func.coalesce(Trip.owner_id, "") != user.id,
                    scope.usable_account()).all())
    if not rows:
        return []
    known = dict(session.query(User.id, User.username).filter(
        User.id.in_({o for _, o in rows if o}), scope.known_account_filter(session, user)).all())
    out: dict[str, set[str]] = {}
    for login, owner in rows:
        out.setdefault(login, set()).add(
            known.get(owner, "someone you don't know here") if owner else "an admin")
    return [{"login": login, "whom": sorted(whom, key=lambda w: (w not in known.values(), w))}
            for login, whom in sorted(out.items())]


def _answering(session: Session, user, user_id: str) -> HouseholdMember:
    _hold_account(session, user.id)
    member = _member(session, user_id)
    if member is None or not _lock(session, member.household_id):
        raise NotFound
    member = _member(session, user_id)
    if member is None or not answers_for(session, user, member):
        raise NotFound
    return member


def confirm_manager(session: Session, user, user_id: str) -> None:
    """The person says this manager is right. The caller has checked that the
    session shows it's them (`second_step.proven_session`), and commits."""
    member = _answering(session, user, user_id)
    member.made_with = member.joined_with = STEP       # who they are is no question either
    _log(session, user_id, user.id, "household_manager_confirmed")


def refuse_manager(session: Session, user, user_id: str) -> None:
    """The person says this manager isn't right: they are a member again. The
    exception to D-288, only for one who waits. Nobody gains by it: if that leaves
    nobody to manage the household, only whoever runs the server can name someone
    (`by_operator`)."""
    from app import managed_accounts
    member = _answering(session, user, user_id)
    managed_accounts.hold_back(session, member.manager_at, {user_id})
    _no_manager(session, member)
    _log(session, user_id, user.id, "household_manager_off")
    session.commit()


def members_to_answer(session: Session, user) -> list[HouseholdMember]:
    """The members who get no automatic shares until somebody says who they are
    (`scope.unsure_members`), for a manager who may say (`may_answer`). A manager who waits is asked about as that first, and a managed
    account as one (`managed_accounts.to_answer`)."""
    if not scope.is_household_manager(session, user):
        return []
    me = scope.household_of(session, user)
    return [m for m in session.query(HouseholdMember).filter(
        HouseholdMember.household_id == me.household_id, HouseholdMember.user_id != user.id,
        HouseholdMember.managed.is_(False), scope.unsure_members(session)).order_by(HouseholdMember.user_id)
        if may_answer(session, user, m.invited_by, m.household_id, own=True) and not waits(session, m)]


def confirm_member(session: Session, user, user_id: str) -> None:
    """A manager says that this member belongs here. As `confirm_manager`: the caller
    has checked the session, and commits. Trips made meanwhile stay unshared."""
    _hold_account(session, user.id)
    me = _mine(session, user)
    member = _other(session, me, user_id)
    if member.user_id not in {m.user_id for m in members_to_answer(session, user)}:
        raise NotFound
    member.joined_with = STEP
    _log(session, user_id, user.id, "household_member_confirmed")


def _hand_up(session: Session, member: HouseholdMember) -> None:
    """A manager goes. The ones they made are as doubtful as before: when nobody is
    sure of this one, they rest on the word this one rested on."""
    if member.role == MANAGER and not _is(session, member, scope.sure_managers(session)):
        session.query(HouseholdMember).filter(
            HouseholdMember.manager_by == member.user_id,
            HouseholdMember.user_id != member.user_id).update(
            {"manager_by": member.manager_by}, synchronize_session="fetch")
        session.query(HouseholdMember).filter(
            HouseholdMember.invited_by == member.user_id).update(
            {"invited_by": member.manager_by}, synchronize_session="fetch")
        from app import managed_accounts
        managed_accounts.hand_up(session, member.user_id, responsible(
            session, member.manager_by, member.household_id))


def _no_manager(session: Session, member: HouseholdMember) -> None:
    """The one way a manager becomes a member."""
    _hand_up(session, member)
    member.role = MEMBER
    member.manager_by = member.made_with = member.manager_at = None
    _cancel_sent(session, member)


def doubted(session: Session, user) -> list[dict]:
    """People brought into a household, or given a login, with only a password, who wait for
    this account's answer: also when it has left since."""
    rows = (session.query(TravelerIdentity, User.username, Household.name)
            .outerjoin(User, User.traveler_id == TravelerIdentity.id)
            .outerjoin(Household, Household.id == TravelerIdentity.household_id)
            .filter(scope.in_doubt(session), or_(
                        TravelerIdentity.brought_by == user.id,
                        TravelerIdentity.household_id.in_(session.query(
                            HouseholdMember.household_id).filter(
                            HouseholdMember.manager_by == user.id))),
                    func.coalesce(TravelerIdentity.brought_with, "") != REFUSED)
            .order_by(TravelerIdentity.display_name, TravelerIdentity.id).all())
    rows = [r for r in rows if _brought_for(session, user, r[0])]
    return [{"id": t.id, "name": t.display_name, "at": t.brought_at, "login": username,
             "household": home} for t, username, home in rows if username or home]


def _brought_for(session: Session, user, person: TravelerIdentity) -> bool:
    """Is it this account's to say whether bringing in this person, or approving their
    login, was right? Not every sure manager's: only it knows whom it brought. A login is
    about the approver's own trips, so nobody else can answer in its place."""
    home_id = person.household_id
    if home_id is None:
        by = _member(session, person.brought_by) if person.brought_by == user.id else None
        home_id = by.household_id if by is not None else None
        if person.brought_by != user.id:
            return False
    return may_answer(session, user, person.brought_by, home_id, any_manager=False,
                      own=True)


def _doubted(session: Session, user, traveler_id: int) -> TravelerIdentity:
    _hold_account(session, user.id)
    home_id = session.query(TravelerIdentity.household_id).filter(
        TravelerIdentity.id == traveler_id).scalar()
    if home_id is not None:
        _lock(session, home_id)
    person = _hold_person(session, traveler_id, scope.in_doubt(session))
    if not _brought_for(session, user, person):
        raise NotFound
    return person


def stand_by(session: Session, user, traveler_id: int) -> None:
    """It was them: the household's managers can open the person, or the account is
    on this person's own trips. The caller has checked the session, and commits."""
    person = _doubted(session, user, traveler_id)
    person.brought_with = STEP
    trips = session.query(Trip.id).filter(Trip.owner_id == user.id)
    session.query(TripTraveler).filter(
        TripTraveler.traveler_id == traveler_id, TripTraveler.trip_id.in_(trips)).update(
        {"awaiting_owner": False}, synchronize_session=False)
    session.query(RosterWait).filter(
        RosterWait.traveler_id == traveler_id, RosterWait.owner_id == user.id).delete(
        synchronize_session=False)


def take_back(session: Session, user, traveler_id: int) -> None:
    """It wasn't them. Someone in a household who is still this account's to get
    back goes back to it; otherwise nothing moves, and the person stays closed, or
    the login off this account's trips."""
    person = _doubted(session, user, traveler_id)
    if person.household_id is not None and person.owner_id == user.id:
        _out(session, person, user.id)
        _log(session, user.id, user.id, "household_person_handed_back")
    else:
        person.brought_with = REFUSED
    session.commit()


def shut(session: Session, *where) -> None:
    """Logins approved with only a password: off the trips of the account they were
    approved with, until it answers (`TripTraveler.awaiting_owner`)."""
    for tid, by in session.query(TravelerIdentity.id, TravelerIdentity.brought_by).join(
            User, User.traveler_id == TravelerIdentity.id).filter(
            TravelerIdentity.brought_by.isnot(None), *where).all():
        session.query(TripTraveler).filter(
            TripTraveler.traveler_id == tid, TripTraveler.trip_id.in_(
                session.query(Trip.id).filter(
                    Trip.owner_id == by, scope.not_linked()))).update(
            {"awaiting_owner": True}, synchronize_session=False)


def _mark(session: Session, word: str, *where) -> None:
    """By id, as the purge holds people (`account_purge._hold_everyone`)."""
    for (i,) in session.query(TravelerIdentity.id).filter(*where).order_by(
            TravelerIdentity.id).all():
        session.query(TravelerIdentity).filter(TravelerIdentity.id == i, *where).update(
            {"brought_with": word}, synchronize_session="fetch")


def _made_by(session: Session, user_id: str, start: datetime) -> set[str]:
    """The managers this account made since `start`, and whoever those made in turn."""
    seen, made = {user_id}, [user_id]
    while made:
        made = [u for (u,) in session.query(HouseholdMember.user_id).filter(
            HouseholdMember.role == MANAGER, HouseholdMember.manager_by.in_(made),
            HouseholdMember.user_id.notin_(seen), HouseholdMember.manager_at >= start,
            func.coalesce(HouseholdMember.made_with, "") != STEP)]
        seen.update(made)
    return seen - {user_id}


def step_proven(session: Session, user) -> None:
    """This person's second step shows it's them from now on. What their password
    alone did in the 30 days before waits for them, also if they later turn the step
    off: managers they made, whoever those made in turn, people they brought in and
    logins they approved. The caller commits."""
    from app.second_step import IN_DOUBT
    session.flush()
    from app import managed_accounts
    start = _now() - IN_DOUBT
    managed_accounts.drop_deletions(session, _made_by(session, user.id, start) | {user.id})
    theirs = TravelerIdentity.brought_by == user.id
    brought = (theirs, TravelerIdentity.brought_with.is_(None),
               TravelerIdentity.brought_at >= start)
    held: set[str] = set()
    while True:
        # Every household it touches first, in the order `hold_for_deletion` takes them,
        # then the people by id: closing one, or an account going, would else wait for this
        # while this waits for it. Looked up again once they are held.
        made = _made_by(session, user.id, start)
        # Their own too, and where someone they or those let in is: whoever joins at
        # this moment is seen here, or sees the proven step (`accept`).
        homes = {h for (h,) in session.query(HouseholdMember.household_id).filter(or_(
            HouseholdMember.user_id.in_(made | {user.id}),
            HouseholdMember.invited_by.in_(made | {user.id})))} | {
            h for (h,) in session.query(TravelerIdentity.household_id).filter(
                *brought, TravelerIdentity.household_id.isnot(None))} | \
            managed_accounts.homes_of(session, made | {user.id})
        if homes <= held:
            break
        for home_id in sorted(homes - held):
            _lock(session, home_id)
        held |= homes
    session.query(HouseholdMember).filter(HouseholdMember.user_id.in_(made)).update(
        {"made_with": PAUSED}, synchronize_session="fetch")
    managed_accounts.hold_back(session, start, made | {user.id})
    session.query(HouseholdMember).filter(
        HouseholdMember.invited_by.in_(made | {user.id}), HouseholdMember.joined_with.is_(None),
        HouseholdMember.joined_at >= start).update(
        {"joined_with": PAUSED}, synchronize_session="fetch")
    # Sharing with the household is their own choice (D-300), and this may not have been.
    if session.query(HouseholdMember).filter(
            HouseholdMember.user_id == user.id, HouseholdMember.shares_since >= start,
            func.coalesce(HouseholdMember.shares_with, "") != STEP).update(
            {"shares_since": None, "shares_with": None}, synchronize_session="fetch"):
        _log(session, user.id, None, SHARING_PAUSED)
    _mark(session, PAUSED, *brought)
    shut(session, theirs, TravelerIdentity.brought_with == PAUSED)


def lately(session: Session, household_id: str) -> list[dict]:
    """Logins approved, accounts made and people added here in the last 30 days, and who
    did it: what a manager made with somebody's password may have left behind."""
    since = _now() - timedelta(days=30)
    mark = f"household:{household_id}"
    rows = session.query(AccountEvent).filter(AccountEvent.at > since, or_(
        AccountEvent.action.in_(("household_traveller_linked", "household_account_created"))
        & (AccountEvent.detail == mark),
        (AccountEvent.action == "household_person_added")
        & AccountEvent.detail.startswith(mark + ":", autoescape=True))).order_by(
            AccountEvent.at.desc()).all()
    people = {t.id: t.display_name for t in session.query(TravelerIdentity).filter(
        TravelerIdentity.household_id == household_id)}
    accounts = {u.id: u for u in session.query(User).filter(
        User.id.in_({e.user_id for e in rows} | {e.actor_id for e in rows if e.actor_id}))}
    out = []
    for e in rows:
        login = e.action != "household_person_added"
        who, by = accounts.get(e.user_id), accounts.get(e.actor_id)
        tid = (who and who.traveler_id) if login else int(e.detail.rpartition(":")[2])
        name = (who and who.username) if login else people.get(tid)
        if name is not None:                     # an account or a person since gone
            out.append({"id": e.id, "login": login, "name": name,
                        "made": e.action == "household_account_created", "at": e.at,
                        "person_id": tid,
                        "by": by.username if by else "someone whose account is gone",
                        "by_id": e.actor_id})
    return out


_told = RateLimiter(20, 24 * 3600)          # as the mails about links (trip_links)


def _tell(session: Session, user_id: str, what: str, *, always: bool = False,
          doubted_too: bool = False) -> None:
    """Mail the account in whose name something was done, or that it concerns: it may
    have been somebody with the password. Nobody's name in it, and not to an address
    in doubt. `always`: for what has a limit of its own, which others mustn't use up.
    `doubted_too`: about the account itself, whose address the person may have given
    with no more than a password."""
    from app import second_step
    from app.email import send_email
    person = session.get(User, user_id)
    if (person is None or not second_step.link_reaches(person)
            or (second_step.email_doubted(person) and not doubted_too)
            or not (always or _told.allow(person.id))):
        return
    send_email(person.email, "Your Run·dere household changed",
               f"{what} See it under Settings, Household.\n\nAccount: {person.username}"
               "\n\nIf nobody in your household did this, look through who can reach your "
               "trips under Account, and change your password"
               f"{'' if person.auth_source == 'local' else ' at your sign-in provider'}.")


def _tell_managers(session: Session, household_id: str, what: str, *, by: str,
                   but: str = "", always: bool = False) -> None:
    """Mail the managers, and whoever's account did it."""
    ids = {u for (u,) in session.query(User.id).join(
        HouseholdMember, HouseholdMember.user_id == User.id).filter(
        HouseholdMember.household_id == household_id, scope.acting_managers(session),
        scope.usable_account())} | {by}
    for user_id in sorted(ids - {but}):
        _tell(session, user_id, what, always=always)


def _other_managers(session: Session, me: HouseholdMember) -> int:
    """Managers besides this one who can act: not closed, on their way out or
    waiting to be confirmed."""
    return (session.query(HouseholdMember)
            .join(User, User.id == HouseholdMember.user_id)
            .filter(HouseholdMember.household_id == me.household_id,
                    scope.acting_managers(session), HouseholdMember.user_id != me.user_id,
                    scope.usable_account()).count())


def _name(raw: str) -> str:
    name = (raw or "").strip()
    if not name or len(name) > MAX_NAME or not name.isprintable():
        raise Refused(f"Give the household a name of up to {MAX_NAME} characters.")
    return name


# ------------------------------------------------------------------ the household
def _join(session: Session, user_id: str, household_id: str, role: str, *,
          invited_by: str | None = None, joined_with: str | None = None) -> None:
    try:
        with session.begin_nested():
            session.add(HouseholdMember(user_id=user_id, household_id=household_id, role=role,
                                        invited_by=invited_by, joined_with=joined_with,
                                        manager_by=user_id if role == MANAGER else None,
                                        manager_at=_now() if role == MANAGER else None))
    except IntegrityError:                # joined another one at the same moment
        raise Refused(_ALREADY) from None
    # Read after the write: the account may have been deleted meanwhile, and
    # the row would outlive it.
    if session.query(User.id).filter(User.id == user_id,
                                     scope.usable_account()).first() is None:
        raise NotFound


def _hold_account(session: Session, user_id: str) -> None:
    """The account before the household, as deleting an account does."""
    session.query(User.id).filter(User.id == user_id).with_for_update().first()


def create(session: Session, user, name: str) -> str:
    name = _name(name)
    _hold_account(session, user.id)
    if _member(session, user.id) is not None:
        raise Refused(_ALREADY)
    home = Household(name=name)
    session.add(home)
    session.flush()
    # Nobody let them in, so there is nothing to be unsure of, also once they step down.
    _join(session, user.id, home.id, MANAGER, joined_with=STEP)
    _log(session, user.id, user.id, "household_created")
    session.commit()
    return home.id


def rename(session: Session, user, name: str) -> None:
    name = _name(name)
    me = _mine(session, user)
    session.get(Household, me.household_id).name = name
    session.commit()


def members(session: Session, household_id: str) -> list[dict]:
    """Who is in it, for its members: username, traveller's name and role."""
    rows = (session.query(HouseholdMember, User.username, TravelerIdentity.display_name)
            .join(User, User.id == HouseholdMember.user_id)
            .outerjoin(TravelerIdentity, TravelerIdentity.id == User.traveler_id)
            .filter(HouseholdMember.household_id == household_id)
            .order_by(User.username).all())
    acting = {u for (u,) in session.query(HouseholdMember.user_id).filter(
        HouseholdMember.household_id == household_id, scope.acting_managers(session))}
    unsure = {u for (u,) in session.query(HouseholdMember.user_id).filter(
        HouseholdMember.household_id == household_id, scope.unsure_members(session))}
    return sorted(({"user_id": m.user_id, "username": username, "name": name,
                    "managed": m.managed, "manager": m.role == MANAGER,
                    "unsure": m.user_id in unsure,
                    "waits": m.role == MANAGER and m.user_id not in acting}
                   for m, username, name in rows),
                  key=lambda p: not p["manager"])


def _other(session: Session, me: HouseholdMember, user_id: str) -> HouseholdMember:
    them = _member(session, user_id)
    if them is None or them.household_id != me.household_id:
        raise NotFound
    return them


def name_manager(session: Session, user, user_id: str) -> None:
    _hold_account(session, user.id)
    me = _mine(session, user)
    them = _other(session, me, user_id)
    if them.managed:
        raise Refused("A managed account can't manage the household. Release it first.")
    if them.role == MANAGER:
        session.commit()
        return
    word = _sure_word(session, user, me)
    them.role, them.manager_by, them.manager_at = MANAGER, user.id, _now()
    them.made_with = word
    if word == STEP:
        them.joined_with = STEP
    _log(session, them.user_id, user.id, "household_manager_on")
    home_id = them.household_id
    session.commit()
    _tell_managers(session, home_id, "Someone became a manager of your household. Managers can "
                   "invite and remove people, and open the profiles of its people without a "
                   "login.", by=user.id, but=user_id)


def _may_go(session: Session, me: HouseholdMember) -> None:
    """The last manager can't. One who waits manages nothing, so they can."""
    if me.role == MANAGER and not waits(session, me) and not _other_managers(session, me):
        raise Refused(_LAST)


def step_down(session: Session, user) -> None:
    me = _mine(session, user, manage=False)
    if me.role != MANAGER:
        raise NotManager
    _may_go(session, me)
    _no_manager(session, me)
    _log(session, user.id, user.id, "household_manager_off")
    session.commit()
    _tell(session, user.id, "You stopped being a manager of your household.")


def remove(session: Session, user, user_id: str) -> None:
    """Take a member out. Not another manager: each manager decides that for
    themself, so neither parent can put the other out. One who waits to be
    confirmed can be made a member first (`refuse_manager`)."""
    them = _other(session, _mine(session, user), user_id)
    if them.role == MANAGER:
        raise Refused("A manager can't be removed. They can step down or leave themself.")
    if them.managed:
        raise Refused("That account is managed here. Release it or delete it instead.")
    home_id = them.household_id
    _end(session, them)
    _pass_on(session, home_id, user_id)
    _log(session, user_id, user.id, "household_removed")
    session.commit()


def with_nobody(session: Session, ids, *, closed_too: bool = False) -> list[TravelerIdentity]:
    """Of these people without a login, those nobody could look after, not even once
    someone has been confirmed (SPEC-17 §3.2). `closed_too`: an account that is closed, or
    waits to be deleted, counts as somebody."""
    session.flush()
    out = []
    for t in session.query(TravelerIdentity).filter(
            TravelerIdentity.id.in_(set(ids)), scope.no_account()).order_by(
            TravelerIdentity.display_name, TravelerIdentity.id).all():
        if session.query(TravelerIdentity.id).filter(
                TravelerIdentity.id == t.id, scope.in_doubt(session)).first() is not None:
            # Only they can answer.
            whose = {responsible(session, t.brought_by, t.household_id, own=True)}
        elif t.household_id is None:
            whose = {t.owner_id}
        else:
            whose = {m.user_id for m in _all(session, t.household_id) if m.role == MANAGER}
        there = session.query(User.id).filter(User.id.in_(whose - {None}))
        if not closed_too:
            there = there.filter(scope.usable_account())
        if there.first() is None:
            out.append(t)
    return out


def _alone(session: Session, ids, before: set[int]) -> list[TravelerIdentity]:
    """`with_nobody` after a change, without those who were in that state `before`
    and still have a household for a manager to be named in."""
    return [t for t in with_nobody(session, ids) if t.id not in before or t.household_id is None]


def _nobody_alone(session: Session, ids, before: set[int]) -> None:
    """Ending a membership or a household must not lose a child: ask first."""
    if left := [t.display_name for t in _alone(session, ids, before)]:
        session.rollback()
        raise Refused(f"Nobody could look after {', '.join(left)} any more. Ask whoever runs the "
                      f"server to name a manager first, with {COMMAND}.")


def leave(session: Session, user, copies=()) -> None:
    """The people without a login stay (§6). A manager who goes can take a copy
    of the ones they pick, traveller ids in `copies`."""
    me = _mine(session, user, manage=False)
    if me.managed:
        raise Refused("Your account is managed by this household. Ask a manager to release it "
                      "first.")
    _may_go(session, me)
    home_id, picked = me.household_id, _picked(session, user, me, copies)
    ids = [t.id for t in people(session, home_id)]
    before = {t.id for t in with_nobody(session, ids)}
    from app import managed_accounts
    how = managed_accounts.closing(session, user)
    _end(session, me)
    _pass_on(session, home_id, user.id)
    if _nobody_left(session, home_id):    # the last one who could, who waited
        _close(session, home_id, how=how)
    _nobody_alone(session, ids, before)
    for person in picked:                 # after: the originals' names are free now
        _copy(session, person, user.id)
    _log(session, user.id, user.id, "household_left")
    session.commit()
    _tell(session, user.id, "You left your household.")


def close(session: Session, user, copies=()) -> None:
    """Each person without a login goes back to the manager who added them. The
    one closing it can take a copy of the others, as when leaving."""
    from app import managed_accounts
    released = managed_accounts.hold_all(session, user)
    me = _mine(session, user)
    picked = _picked(session, user, me, copies)
    for m in _all(session, me.household_id):
        _log(session, m.user_id, user.id, "household_closed")
    ids = [t.id for t in people(session, me.household_id)]
    _close(session, me.household_id, by=user.id, how=managed_accounts.closing(session, user))
    _nobody_alone(session, ids, set())
    for person in picked:
        if person.owner_id != user.id:    # they get that one itself
            _copy(session, person, user.id)
    session.commit()
    _tell(session, user.id, "You closed your household.")
    managed_accounts.tell_released(session, released)


def _nobody_left(session: Session, household_id: str) -> bool:
    """Is nobody in it any more but accounts that somebody else would have to manage?"""
    return all(m.managed for m in _all(session, household_id))


def _all(session: Session, household_id: str) -> list[HouseholdMember]:
    return (session.query(HouseholdMember)
            .filter(HouseholdMember.household_id == household_id)
            .order_by(HouseholdMember.joined_at, HouseholdMember.user_id).all())


def _close(session: Session, household_id: str, by: str | None = None,
           how: dict | None = None) -> None:
    """`how`: whose doing it is, for the accounts it releases (`managed_accounts.closing`)."""
    for person in session.query(TravelerIdentity).filter(
            TravelerIdentity.household_id == household_id).order_by(TravelerIdentity.id).all():
        _hand_back(session, person, by)
    session.flush()
    for m in _all(session, household_id):
        _end(session, m, by, how)
    # Kept until they expire, so a "no" also outlasts starting another household.
    _cancel(session, HouseholdInvite.household_id == household_id)
    session.query(Household).filter(Household.id == household_id).delete(
        synchronize_session=False)


def _end(session: Session, member: HouseholdMember, by: str | None = None,
         how: dict | None = None) -> None:
    """The one way a membership ends, whoever ends it. `by`, `how`: who closed the household."""
    if member.managed:                    # closing it releases them all (§4.1)
        from app import managed_accounts
        managed_accounts.let_go(session, member, by or (how or {}).get("by"), how)
    _hand_up(session, member)
    _cancel_sent(session, member)
    household_sharing.end(session, member.user_id)
    # An older invitation must not let someone who was removed straight back in.
    # One sent to a name still shows as waiting: its going would tell the
    # managers whose email they typed.
    to_them = (HouseholdInvite.household_id == member.household_id,
               HouseholdInvite.user_id == member.user_id, HouseholdInvite.answer.is_(None))
    _cancel(session, *to_them, HouseholdInvite.code_hash.isnot(None))
    session.query(HouseholdInvite).filter(*to_them).update(
        {"user_id": None}, synchronize_session=False)
    session.delete(member)
    session.flush()


# ------------------------------------------------------------------ people without a login
# A traveller with `household_id` set and no account (§3). `owner_id` is the
# manager who added them. Every change holds the household, then the person, as
# `acting.hold` does for their profiles.
_PROFILES = (HomeProfile, PackingProfile, DiscoveryProfile)
# Not carried to a copy: what a row is, and for the person whose they are.
_ROW = {"id", "traveler_id", "created_at", "updated_at"}
_WHOSE = {"display_name", "owner_id", "household_id", "kind", "airtrail_user_id",
          "profile_user_id", "details_user_id", "homes_user_id", "packing_user_id",
          "brought_by", "brought_with", "brought_at"}


def people(session: Session, household_id: str) -> list[TravelerIdentity]:
    """The household's people without a login, by name. What its members see of
    them is the name alone; the rest is for its managers."""
    return (session.query(TravelerIdentity)
            .filter(TravelerIdentity.household_id == household_id, scope.no_account())
            .order_by(TravelerIdentity.display_name, TravelerIdentity.id).all())


def can_bring(session: Session, user) -> list[TravelerIdentity]:
    """Who this person could bring in: travellers they made themself, that no
    account and no household has. Never someone else's (D-265), nor a name on a trip
    they joined on another server (SPEC-14 §6.1)."""
    return (session.query(TravelerIdentity)
            .filter(*_bringable(user)).order_by(TravelerIdentity.display_name).all())


def _bringable(user) -> tuple:
    # Not `self`: its homes and preferences are also the server's defaults.
    return (TravelerIdentity.owner_id == user.id, TravelerIdentity.household_id.is_(None),
            TravelerIdentity.kind != "self", scope.own_people(), scope.no_account())


def _hold_person(session: Session, traveler_id: int, *where) -> TravelerIdentity:
    """Hold the row until the transaction ends, then see whether it still fits.
    The caller holds the household."""
    session.flush()
    row = session.query(TravelerIdentity).filter(TravelerIdentity.id == traveler_id)
    row.update({"display_name": TravelerIdentity.display_name}, synchronize_session=False)
    found = row.filter(*where).populate_existing().one_or_none()
    if found is None:
        raise NotFound
    return found


def _person(session: Session, user, traveler_id: int) -> TravelerIdentity:
    """Someone this manager looks after, with the household and the person held."""
    _mine(session, user)
    return _hold_person(session, traveler_id, scope.managed_people(session, user))


def _person_name(raw: str) -> str:
    name = (raw or "").strip()
    if not name or len(name) > MAX_PERSON_NAME or not name.isprintable():
        raise Refused(f"Give a name of up to {MAX_PERSON_NAME} characters.")
    return name


def _free_name(session: Session, person: TravelerIdentity, owner_id: str | None) -> str:
    """The person's name, or "Name (2)" when `owner_id` already has someone else
    by it: names are unique per owner (D-265) outside a household, and a person
    leaving one, or changing hands, must never fail on one."""
    session.flush()
    taken = {n for (n,) in session.query(TravelerIdentity.display_name).filter(
        TravelerIdentity.owner_id == owner_id, TravelerIdentity.id != person.id,
        scope.own_people())}
    name, n = person.display_name, 2
    while name in taken:
        name, n = f"{person.display_name[:MAX_PERSON_NAME - 6]} ({n})", n + 1
    return name


def give(session: Session, person: TravelerIdentity, owner_id: str) -> None:
    """The person is `owner_id`'s now, under a name that is free there."""
    if person.owner_id != owner_id:
        person.display_name = _free_name(session, person, owner_id)
        person.owner_id = owner_id
        session.flush()


def _out(session: Session, person: TravelerIdentity, owner_id: str | None) -> None:
    """Out of the household, and `owner_id`'s under a name that is free there."""
    person.display_name = _free_name(session, person, owner_id)
    person.household_id, person.owner_id = None, owner_id
    person.brought_by = person.brought_with = person.brought_at = None
    session.flush()


def _used_here(session: Session, household_id: str, name: str, but: int | None = None) -> bool:
    """Is someone in the household called this? Its managers see all of them."""
    return any(p.id != but and p.display_name.casefold() == name.casefold()
               for p in people(session, household_id))


def _room_for_one(session: Session, household_id: str) -> None:
    if len(people(session, household_id)) >= MAX_PEOPLE:
        raise Refused(f"A household can have {MAX_PEOPLE} people without a login.")


_ADDED = ("You added someone without a login to your household. Its managers can open their homes, "
          "travel details, packing and preferences.")


def add_person(session: Session, user, name: str) -> int:
    name = _person_name(name)
    _hold_account(session, user.id)
    me = _mine(session, user)
    _room_for_one(session, me.household_id)
    if _used_here(session, me.household_id, name):
        raise Refused(f"Someone in the household is called {name}. Choose another name.")
    if session.query(TravelerIdentity.id).filter(
            TravelerIdentity.owner_id == user.id, TravelerIdentity.household_id.is_(None),
            scope.own_people(), TravelerIdentity.display_name == name).first() is not None:
        raise Refused(f"You already have a traveller called {name}. "
                      "Bring them in, or choose another name.")
    person = TravelerIdentity(display_name=name, kind="guest", owner_id=user.id,
                              household_id=me.household_id, brought_by=user.id,
                              brought_with=_word(session, user), brought_at=_now())
    session.add(person)
    session.flush()
    _log(session, user.id, user.id, "household_person_added",
         f"household:{me.household_id}:{person.id}")
    session.commit()
    _tell(session, user.id, _ADDED)
    return person.id


def bring_in(session: Session, user, traveler_id: int) -> int:
    """A traveller this manager made joins the household. A trip's placeholder
    guest (D-100) becomes a real one: they are going to have a profile."""
    _hold_account(session, user.id)
    me = _mine(session, user)
    person = _hold_person(session, traveler_id, *_bringable(user))
    _room_for_one(session, me.household_id)
    if _used_here(session, me.household_id, person.display_name):
        raise Refused(f"Someone in the household is called {person.display_name}. "
                      "Rename one of them first.")
    person.household_id, person.generic = me.household_id, False
    person.brought_by, person.brought_at = user.id, _now()
    person.brought_with = _word(session, user)
    _log(session, user.id, user.id, "household_person_added",
         f"household:{me.household_id}:{person.id}")
    session.commit()
    _tell(session, user.id, _ADDED)
    return person.id


def rename_person(session: Session, user, traveler_id: int, name: str) -> None:
    """Compared with the household's own people alone. Which other names the
    manager who added them uses isn't this one's to learn."""
    name = _person_name(name)
    person = _person(session, user, traveler_id)
    if _used_here(session, person.household_id, name, but=person.id):
        raise Refused(f"Someone in the household is called {name}. Choose another name.")
    person.display_name = name
    session.commit()


def remove_person(session: Session, user, traveler_id: int) -> None:
    """Delete someone the household looks after: homes, travel details, packing
    and preferences. A trip they are on keeps their name, as when an account is
    deleted (SPEC-13 §3.5), and nothing else of them."""
    from app import account_purge
    from app.trips import who
    askers = _hold_askers(session, traveler_id)
    person = _person(session, user, traveler_id)
    for model in _PROFILES:
        session.query(model).filter(model.traveler_id == person.id).delete(
            synchronize_session=False)
    _drop_requests(session, person.id, askers)
    if account_purge._referenced(session, person.id):
        _out(session, person, person.owner_id)
        who.nobodys_words(session, person)
    else:
        session.delete(person)
    _log(session, user.id, user.id, "household_person_removed")
    session.commit()


def hand_back(session: Session, user, traveler_id: int) -> None:
    """Take someone out of the household, with everything entered for them. They
    go to the manager who added them (§6)."""
    _hand_back(session, _person(session, user, traveler_id), user.id)
    _log(session, user.id, user.id, "household_person_handed_back")
    session.commit()
    _tell(session, user.id, "You took someone without a login out of your household.")


def _hand_back(session: Session, person: TravelerIdentity, by: str | None) -> None:
    """`by` gets someone whose own manager's account is closed or on its way out:
    they would be out of reach, or deleted with it. Someone in doubt (SPEC-17 §3.2)
    goes to the account that brought them and to nobody else; when it is gone, they are
    nobody's."""
    session.flush()
    if session.query(TravelerIdentity.id).filter(
            TravelerIdentity.id == person.id, scope.in_doubt(session)).first() is not None:
        if by is None and person.owner_id is not None and person.owner_id == person.brought_by:
            _out(session, person, person.owner_id)     # the last account goes, and they with it
            return
        _out(session, person, session.query(User.id).filter(
            User.id == (person.brought_by or _NOBODY), scope.usable_account()).scalar())
        return
    lost = by is not None and session.query(User.id).filter(
        User.id == person.owner_id, scope.usable_account()).first() is None
    _out(session, person, by if lost else person.owner_id)


def _pass_on(session: Session, household_id: str, user_id: str) -> None:
    """Whoever added people to the household has left it: they stay, and are now
    another manager's to get back, or nobody's while there is none."""
    heir = next(iter(_managers(session, household_id)), None)
    for person in session.query(TravelerIdentity).filter(
            TravelerIdentity.household_id == household_id,
            TravelerIdentity.owner_id == user_id).order_by(TravelerIdentity.id).all():
        # The name is made free when they leave (_out).
        person.owner_id = heir.user_id if heir else None
    session.flush()


def _picked(session: Session, user, me: HouseholdMember, ids) -> list[TravelerIdentity]:
    """The people a manager going takes a copy of. A member sees names only, so
    there is nothing for them to copy."""
    ids = set(ids)
    if not ids:
        return []
    if not _is(session, me, scope.acting_managers(session)):
        raise NotManager
    found = session.query(TravelerIdentity).filter(
        TravelerIdentity.id.in_(ids), scope.managed_people(session, user)).order_by(
        TravelerIdentity.display_name, TravelerIdentity.id).all()
    if len(found) != len(ids):
        raise NotFound
    return found


def _copy(session: Session, person: TravelerIdentity, owner_id: str) -> None:
    """The person as they are now, as a traveller of `owner_id`'s own: name,
    travel details, homes, packing and preferences. On no trip, and from here on
    the two are changed separately. Not what an account now unlinked entered as its
    own: no manager may see that (D-294)."""
    from app.trips import who
    def carried(row, but=frozenset()) -> dict:
        return {c.key: copy.deepcopy(getattr(row, c.key)) for c in row.__table__.columns
                if c.key not in _ROW | but}
    hidden = {p for p in who.PARTS if who.profile_hidden(person, None, p)}
    whose = _WHOSE | (set(who.DETAILS) if "details" in hidden else set())
    twin = TravelerIdentity(**carried(person, whose), kind="guest", owner_id=owner_id,
                            display_name=_free_name(session, person, owner_id))
    session.add(twin)
    session.flush()
    for part, model in zip(("homes", "packing", "preferences"), _PROFILES):
        if part in hidden:
            continue
        for row in session.query(model).filter(model.traveler_id == person.id).all():
            session.add(model(**carried(row), traveler_id=twin.id))
    session.flush()


# --- a person gets a login (§6): they ask to be linked (D-250), a manager answers
def link_requests(session: Session, user) -> list[dict]:
    """Accounts asking to be linked to someone this manager looks after."""
    rows = (session.query(User, TravelerIdentity)
            .join(TravelerIdentity, TravelerIdentity.id == User.requested_traveler_id)
            .filter(scope.managed_people(session, user),
                    User.requested_household_id == TravelerIdentity.household_id,
                    User.traveler_id.is_(None), scope.usable_account())
            .order_by(User.username).all())
    return [{"user_id": u.id, "username": u.username, "person_id": t.id,
             "name": t.display_name} for u, t in rows]


def _hold_askers(session: Session, traveler_id: int, *also: str) -> list[str]:
    """Hold every account that asks to be this person, before the household and in
    one order: two managers answering two of them at once would otherwise each
    wait for the account the other holds."""
    ids = {u for (u,) in session.query(User.id).filter(
        User.requested_traveler_id == traveler_id)} | set(also)
    for user_id in sorted(ids):
        _hold_account(session, user_id)
    return sorted(ids)


def _drop_requests(session: Session, traveler_id: int, held: list[str]) -> None:
    """Only the ones held. One made this very moment stays, and is refused later:
    nothing links a second account to someone. `link_requested_at` stays, so the
    account isn't told: its page can't show more than for a request that matched
    nobody (`ask_managers`)."""
    session.query(User).filter(User.requested_traveler_id == traveler_id,
                               User.id.in_(held)).update(
        {"requested_traveler_id": None, "requested_household_id": None},
        synchronize_session=False)


def _asking(person: TravelerIdentity, user_id: str) -> tuple:
    return (User.id == user_id, User.requested_traveler_id == person.id,
            User.requested_household_id == person.household_id,
            User.traveler_id.is_(None), scope.usable_account())


def ask_managers(session: Session, user, name: str, manager: str | None = None) -> list[str]:
    """Someone with no traveller says they are `name`, a person in a household
    whose manager has the username `manager`; or with None, in their own household.
    Returns whom to email. Caller commits.

    A name alone never reaches a household, and nobody learns whether the name or
    the username was right: a request that matched nobody is kept too, looks the
    same to the person asking, and takes the same queries. Each household is
    emailed once per account, however often it asks and by whatever names."""
    _hold_account(session, user.id)
    home_id = (session.query(HouseholdMember.household_id)
               .join(User, User.id == HouseholdMember.user_id)
               .filter(User.username == manager.strip(), scope.acting_managers(session),
                       scope.usable_account()).scalar() if manager is not None
               else getattr(scope.household_of(session, user), "household_id", None))
    same = [p for p in people(session, home_id or _NOBODY)
            if p.display_name.casefold() == name.strip().casefold()]
    person = same[0] if same else None
    asked = f"household:{home_id}" if person is not None else None
    told = session.query(AccountEvent.id).filter(
        AccountEvent.user_id == user.id, AccountEvent.action == "link_requested",
        AccountEvent.detail == (asked or _NOBODY)).first() is not None
    emails = [e for (e,) in session.query(User.email)
              .join(HouseholdMember, HouseholdMember.user_id == User.id)
              .filter(HouseholdMember.household_id == (home_id if person else _NOBODY),
                      scope.acting_managers(session), User.email.isnot(None),
                      User.id != user.id, scope.usable_account())]
    session.query(User).filter(User.id == user.id).update(
        {"requested_traveler_id": person.id if person else None,
         "requested_household_id": home_id if person else None,
         "link_requested_at": _now()}, synchronize_session="fetch")
    session.add(AccountEvent(user_id=user.id, actor_id=user.id, action="link_requested",
                             detail=asked))
    return [] if told else emails


def approve_link(session: Session, user, traveler_id: int, user_id: str) -> None:
    """The person has an account now, and is their own from here: no manager can
    act for them (scope.can_act_for). Approving puts nobody in the household;
    that takes an invitation and their own yes. What the managers entered stays,
    and counts on a trip once the person says so themself (D-289).

    Being on a trip with an account means editing it (D-199), which someone can
    only give for their own trips. On every other one, also of other accounts in the
    household, the person stays a name until that trip's owner agrees
    (`awaiting_owner`). A copy of a trip on another server is only ever its
    joiner's, so there is nothing to agree to."""
    askers = _hold_askers(session, traveler_id, user_id, user.id)
    person = _person(session, user, traveler_id)
    home_id = person.household_id
    # In one statement, so a request they just took back isn't answered.
    if not session.query(User).filter(*_asking(person, user_id)).update(
            {"requested_traveler_id": None, "requested_household_id": None,
             "link_requested_at": None}, synchronize_session=False):
        raise Refused("That request is no longer open.")
    try:
        authn.link_traveller(session, session.get(User, user_id), person.id,
                             only_unlinked=True, household_id=home_id)
    except (authn.NotLinkable, authn.TravellerTaken):
        session.rollback()
        raise Refused("That request is no longer open.") from None
    login_given(session, user, person, user_id, askers)
    _log(session, user_id, user.id, "household_traveller_linked", f"household:{home_id}")
    session.commit()
    _tell_managers(session, home_id, "A login was approved for one of its people. They are now an "
                   "account of their own, and are on the trips owned by whoever approved it. "
                   "Other people's trips wait for their owner.", by=user.id)
    session.expire_all()


def login_given(session: Session, user, person: TravelerIdentity, user_id: str,
                askers: list[str]) -> None:
    """What it means for a household's person that `user_id` is their account now,
    which `user`, a manager, approved or made (D-291)."""
    session.query(TripTraveler).filter(
        TripTraveler.traveler_id == person.id,
        TripTraveler.trip_id.notin_(session.query(Trip.id).filter(
            or_(Trip.owner_id.in_((user.id, user_id)), ~scope.not_linked())))
    ).update({"awaiting_owner": True}, synchronize_session=False)
    _out(session, person, user_id)       # D-265: a linked traveller is their account's
    person.brought_by, person.brought_at = user.id, _now()
    person.brought_with = _word(session, user)
    session.flush()
    shut(session, TravelerIdentity.id == person.id, scope.in_doubt(session))
    _drop_requests(session, person.id, askers)    # who else said they were them


def decline_link(session: Session, user, traveler_id: int, user_id: str) -> None:
    """Not them. As with an invitation, the "no" isn't told: to the account it
    still waits, as it would had its name matched nobody. So it is in the
    manager's log, not the account's."""
    _hold_account(session, user_id)
    person = _person(session, user, traveler_id)
    if not session.query(User).filter(*_asking(person, user_id)).update(
            {"requested_traveler_id": None, "requested_household_id": None},
            synchronize_session=False):
        raise Refused("That request is no longer open.")
    _log(session, user.id, user.id, "household_link_request_dismissed")
    session.commit()


# ------------------------------------------------------------------ inviting
def _cancel(session: Session, *where) -> int:
    return session.query(HouseholdInvite).filter(
        *where, HouseholdInvite.cancelled_at.is_(None)).update(
        {"cancelled_at": _now()}, synchronize_session=False)


def _cancel_sent(session: Session, member: HouseholdMember) -> None:
    """What a manager sent ends when they stop being one, sign-in links included."""
    from app import managed_accounts
    managed_accounts.drop_links(session, AccountMark.link_by == member.user_id,
                                AccountMark.link_with.is_distinct_from(managed_accounts.ADMIN))
    _cancel(session, HouseholdInvite.household_id == member.household_id,
            HouseholdInvite.created_by == member.user_id)


def _sent(me: HouseholdMember):
    """This household's invitations, and the manager's own from one they closed:
    starting another household resets neither the limit nor a "no"."""
    return or_(HouseholdInvite.household_id == me.household_id,
               HouseholdInvite.created_by == me.user_id)


def _room(session: Session, me: HouseholdMember) -> None:
    # Two managers asking the same person count once.
    asked = func.count(func.distinct(func.coalesce(HouseholdInvite.typed, HouseholdInvite.id)))
    if session.query(asked).filter(_sent(me)).scalar() >= MAX_LIVE:
        raise Refused(f"A household can have {MAX_LIVE} invitations at a time. "
                      f"Each one ends after {DAYS} days.")


def _drop_expired(session: Session, me: HouseholdMember) -> None:
    session.query(HouseholdInvite).filter(
        _sent(me), HouseholdInvite.expires_at <= _now()).delete(synchronize_session=False)


def invite(session: Session, user, typed: str) -> None:
    """Invite the account this text names exactly, if there is one. Same row
    and same answer either way, after the same queries: how long it takes mustn't
    tell either.

    Each manager who asks has a row of their own, and the list shows the text
    once. So a "no" stays with everyone who asked, whichever of them later leaves
    or starts another household, and one manager's asking outlives another's."""
    typed = (typed or "").strip()
    if not typed or len(typed) > 255 or not typed.isprintable():
        raise Refused("Type a username or an email address.")
    me = _mine(session, user)
    _drop_expired(session, me)
    target = trip_sharing.match_account(session, typed)
    probe = target.id if target else _NOBODY
    here = session.query(HouseholdMember.user_id).filter(
        HouseholdMember.user_id == probe,
        HouseholdMember.household_id == me.household_id).count() > 0
    said_no = session.query(HouseholdInvite.id).filter(
        _sent(me), HouseholdInvite.user_id == probe,
        HouseholdInvite.answer == DECLINED).count() > 0
    # Someone already in has nothing to be asked; the manager sees no difference.
    target_id = target.id if target and not here else None
    asked = (session.query(HouseholdInvite)
             .filter_by(household_id=me.household_id, typed=typed).all())
    row = next((r for r in asked if r.created_by == user.id), None)
    word = _word(session, user)
    if row is not None and row.cancelled_at is None and row.answer != ACCEPTED:
        if word == STEP:                  # asked again, and now it shows that it's them
            row.made_with = STEP
        session.commit()
        return                            # already waiting
    if row is None:
        if not asked:
            _room(session, me)
        row = HouseholdInvite(household_id=me.household_id, typed=typed, created_by=user.id)
        session.add(row)
    now = _now()
    row.user_id, row.made_with = target_id, word
    row.created_at, row.expires_at, row.cancelled_at = now, now + timedelta(days=DAYS), None
    row.answer = DECLINED if said_no and target_id else None
    _log(session, user.id, user.id, "household_invited")
    session.commit()


def make_link(session: Session, user) -> str:
    """A one-time secret for someone who has no account yet. Returned once; only
    its hash is kept. It opens no registration: they make an account only where
    the server lets them (§6)."""
    me = _mine(session, user)
    _drop_expired(session, me)
    _room(session, me)
    code = "yhh_" + secrets.token_urlsafe(32)
    session.add(HouseholdInvite(household_id=me.household_id, created_by=user.id,
                                code_hash=_hash(code), made_with=_word(session, user),
                                expires_at=_now() + timedelta(days=DAYS)))
    _log(session, user.id, user.id, "household_link_made")
    session.commit()
    return code


def _same(row: HouseholdInvite):
    """This invitation, and the other managers' to the same text."""
    if row.typed is None:
        return HouseholdInvite.id == row.id
    return (HouseholdInvite.household_id == row.household_id) & (HouseholdInvite.typed == row.typed)


def waiting(session: Session, household_id: str) -> list[HouseholdInvite]:
    """The household's invitations as its managers see them, each text once. A
    declined one still shows."""
    rows = (session.query(HouseholdInvite)
            .filter(HouseholdInvite.household_id == household_id,
                    HouseholdInvite.cancelled_at.is_(None),
                    or_(HouseholdInvite.answer.is_(None), HouseholdInvite.answer == DECLINED),
                    HouseholdInvite.expires_at > _now())
            .order_by(HouseholdInvite.created_at, HouseholdInvite.id).all())
    first: dict[str, HouseholdInvite] = {}
    for r in rows:
        first.setdefault(r.typed or r.id, r)
    return list(first.values())


def cancel_invite(session: Session, user, invite_id: str) -> None:
    """Take an invitation back, whichever managers sent it. The rows stay until
    they expire, so that asking again doesn't undo a "no" (or the limit)."""
    me = _mine(session, user)
    row = session.get(HouseholdInvite, invite_id)
    if row is None or row.household_id != me.household_id:
        raise NotFound
    _cancel(session, _same(row))
    session.commit()


# ------------------------------------------------------------------ the other person
def _open(session: Session, *where):
    """(invitation, household, sender's username) for each invitation that can
    still be answered: live, unanswered, and its sender still manages."""
    return (session.query(HouseholdInvite, Household, User.username)
            .join(Household, Household.id == HouseholdInvite.household_id)
            .join(User, User.id == HouseholdInvite.created_by)
            .join(HouseholdMember, (HouseholdMember.user_id == User.id)
                  & (HouseholdMember.household_id == Household.id)
                  & scope.acting_managers(session))
            .filter(HouseholdInvite.answer.is_(None), HouseholdInvite.cancelled_at.is_(None),
                    HouseholdInvite.expires_at > _now(), scope.usable_account(), *where)
            .order_by(HouseholdInvite.created_at, HouseholdInvite.id))


def incoming(session: Session, user) -> list[dict]:
    """Invitations for this person: who asks, and the household's name. Not who
    else is in it, until they say yes."""
    if user is None:
        return []
    out = {}
    for row, home, sender in _open(session, HouseholdInvite.user_id == user.id):
        out.setdefault(home.id, {"id": row.id, "household": home.name, "from_username": sender,
                                 "expires_at": row.expires_at})
    return list(out.values())             # asked by name and by email: once


def claim(session: Session, user, code: str) -> None:
    """Someone signed in brings a one-time link. It becomes an invitation to
    them, which they still answer. Whoever holds the link can do this until it is
    answered, so opening it on the wrong account loses nothing."""
    if scope.household_of(session, user) is not None:
        raise Refused(_ALREADY)
    by_code = HouseholdInvite.code_hash == _hash((code or "").strip())
    found = _open(session, by_code).first()
    if found is None or not _lock(session, found[0].household_id):
        raise Refused(_BAD_LINK)
    found = _open(session, by_code).first()
    if found is None:
        raise Refused(_BAD_LINK)
    found[0].user_id = user.id
    session.commit()


def _for_me(session: Session, user, invite_id: str) -> HouseholdInvite:
    """An invitation sent to this person, with its household locked."""
    mine = (HouseholdInvite.id == invite_id, HouseholdInvite.user_id == user.id)
    row = session.query(HouseholdInvite).filter(*mine).one_or_none()
    if row is None:
        raise NotFound
    _lock(session, row.household_id)
    row = session.query(HouseholdInvite).filter(*mine).one_or_none()
    if row is None:
        raise NotFound
    return row


def accept(session: Session, user, invite_id: str) -> str | None:
    """Join. Saying yes twice is safe. Returns the household when they joined it just
    now: the caller hands it to `tell_joined` once the answer has been sent."""
    _hold_account(session, user.id)
    row = _for_me(session, user, invite_id)
    current = _member(session, user.id)
    if (current is not None and row.answer == ACCEPTED
            and current.household_id == row.household_id):
        return None
    if _open(session, HouseholdInvite.id == row.id).first() is None:
        raise Refused("That invitation has ended. Ask for a new one.")
    if current is not None:
        raise Refused(_ALREADY)
    _join(session, user.id, row.household_id, MEMBER, invited_by=row.created_by,
          joined_with=_let_in_by(session, row))
    session.query(HouseholdInvite).filter(_same(row)).update(
        {"answer": ACCEPTED}, synchronize_session=False)
    _log(session, user.id, user.id, "household_joined")
    home_id = row.household_id
    session.commit()
    return home_id


def tell_joined(user_id: str, household_id: str) -> None:
    """The mails about somebody who joined. After the answer and in a session of its own:
    each takes time, and how long the answer took would tell how many there share (§11)."""
    from app.db import SessionLocal
    with SessionLocal() as session:
        _tell(session, user_id, "You joined a household.")
    tell_sharers(user_id, household_id)


def tell_sharers(user_id: str, household_id: str) -> None:
    """Whoever shares their new trips now shares them with one more, and only they hear
    it. After the answer, as `tell_joined`: also of an account a manager made."""
    from app.db import SessionLocal
    with SessionLocal() as session:
        for (sharer,) in session.query(HouseholdMember.user_id).filter(
                HouseholdMember.household_id == household_id, HouseholdMember.user_id != user_id,
                HouseholdMember.shares_since.isnot(None)).order_by(HouseholdMember.user_id).all():
            _tell(session, sharer, "Someone joined it. You share new trips with your household, "
                  "so they can view the ones you make from now on. You can turn that off.")


def _let_in_by(session: Session, row: HouseholdInvite) -> str | None:
    """How sure it is that the household wants this person (`scope.unsure_members`):
    as sure as the session that invited them, and never surer than its manager."""
    from app import second_step
    if row.made_with == STEP:
        sent = _member(session, row.created_by)
        return STEP if _is(session, sent, scope.sure_managers(session)) else None
    return PAUSED if second_step.has_proven(session, session.get(User, row.created_by)) else None


def decline(session: Session, user, invite_id: str) -> None:
    """Say no, to every way this household asked. The managers aren't told."""
    row = _for_me(session, user, invite_id)
    session.query(HouseholdInvite).filter(
        HouseholdInvite.household_id == row.household_id, HouseholdInvite.user_id == user.id,
        HouseholdInvite.answer.is_(None)).update({"answer": DECLINED}, synchronize_session=False)
    session.commit()


# ------------------------------------------------------------------ housekeeping
def hold_for_deletion(session: Session, user_id: str) -> list[str]:
    """The households `account_deleted` changes, held. All of them before anything
    is read, and in one order, so two accounts going at once can't wait for each
    other. The purge asks first of all, as people are held after households."""
    _hold_account(session, user_id)
    homes = {h for (h,) in session.query(HouseholdInvite.household_id).filter(
        HouseholdInvite.created_by == user_id)}
    homes |= {h for (h,) in session.query(HouseholdMember.household_id).filter(
        HouseholdMember.user_id == user_id)}
    return [h for h in sorted(homes) if _lock(session, h)]


def going(session: Session, user_id: str) -> tuple[dict[str, int], list[tuple[int, str]]]:
    """`account_deleted`, and the people without a login it leaves with nobody: (id,
    name), for whoever runs the server to give to someone (`give_to`)."""
    me = _member(session, user_id)
    ids = {t.id for t in people(session, me.household_id)} if me is not None else set()
    ids |= {i for (i,) in session.query(TravelerIdentity.id).filter(
        TravelerIdentity.brought_by == user_id, TravelerIdentity.household_id.isnot(None))}
    before = {t.id for t in with_nobody(session, ids)}
    gone = account_deleted(session, user_id)
    return gone, [(t.id, t.display_name) for t in _alone(session, ids, before)]


def left_by_deleting(session: Session, user_id: str) -> list[tuple[int, str]]:
    """Whom `going` would name, for the page that asks first. The real thing, rolled
    back, so it can't say something else: call it before the session holds anything."""
    if _member(session, user_id) is None and session.query(TravelerIdentity.id).filter(
            TravelerIdentity.brought_by == user_id).first() is None:
        return []
    try:
        # As when it is really due: the account can't be the one to have them.
        session.query(User).filter(User.id == user_id).update(
            {"deletion_due_at": _now()}, synchronize_session=False)
        return going(session, user_id)[1]
    finally:
        session.rollback()


def account_deleted(session: Session, user_id: str) -> dict[str, int]:
    """What deleting an account does here (§6), in the purge's transaction.
    Returns how many rows went, by table."""
    gone = {}
    sent = HouseholdInvite.created_by == user_id
    still = hold_for_deletion(session, user_id)
    me = _member(session, user_id)        # afresh: a manager may have removed them meanwhile
    if me is not None and me.household_id in still:
        home_id, managed_it = me.household_id, me.role == MANAGER
        was = (me.manager_by, me.made_with, me.manager_at)
        if waits(session, me):
            # Passed on to them, but never theirs to open: not deleted along with them.
            session.query(TravelerIdentity).filter(
                TravelerIdentity.household_id == home_id, TravelerIdentity.owner_id == user_id,
                func.coalesce(TravelerIdentity.brought_by, "") != user_id).update(
                {"owner_id": None}, synchronize_session="fetch")
        me.managed = False                # deleted, not released
        _end(session, me)
        gone["household_members"] = 1
        # Only a manager's going hands it on: a plain member's must not promote
        # anyone while nobody can manage it (§6).
        if (managed_it or _nobody_left(session, home_id)) and _succeed(
                session, home_id, user_id, *was):
            gone["households"] = 1
        else:
            _pass_on(session, home_id, user_id)
    # A "no" to an invitation they sent still counts for the household, so the
    # rows pass to another manager. `_end` cancelled them all, answered or not:
    # which ones leave the list must not show who said no. What was typed goes.
    for home_id in still:
        heir = next(iter(_managers(session, home_id)), None)
        if heir is not None:
            session.query(HouseholdInvite).filter(
                sent, HouseholdInvite.household_id == home_id).update(
                {"created_by": heir.user_id, "typed": None}, synchronize_session=False)
    session.query(HouseholdMember).filter(
        HouseholdMember.manager_by == user_id, HouseholdMember.user_id != user_id).update(
        {"manager_by": None}, synchronize_session=False)
    session.query(HouseholdMember).filter(HouseholdMember.invited_by == user_id).update(
        {"invited_by": None}, synchronize_session="fetch")
    from app import managed_accounts
    managed_accounts.account_gone(session, user_id)
    session.query(TravelerIdentity).filter(TravelerIdentity.brought_by == user_id).update(
        {"brought_by": None}, synchronize_session="fetch")
    gone["household_invites"] = session.query(HouseholdInvite).filter(sent).delete(
        synchronize_session=False)
    # One sent to them stays, without the link, until it expires: its going
    # would tell the managers there was an account.
    session.query(HouseholdInvite).filter(HouseholdInvite.user_id == user_id).update(
        {"user_id": None}, synchronize_session=False)
    session.flush()
    return gone


def _usable(session: Session, people: list[HouseholdMember]) -> set[str]:
    return {u for (u,) in session.query(User.id).filter(
        User.id.in_([m.user_id for m in people]), scope.usable_account())}


def _managers(session: Session, household_id: str) -> list[HouseholdMember]:
    """Longest-standing first, but the ones who can act before the others."""
    found = [m for m in _all(session, household_id) if m.role == MANAGER]
    usable = _usable(session, found)
    waiting = {m.user_id for m in found if waits(session, m)}
    return sorted(found, key=lambda m: (m.user_id in waiting, m.user_id not in usable))


def _succeed(session: Session, household_id: str, gone: str, by: str | None,
             made_with: str | None, at: datetime | None) -> bool:
    """After an account went: see that somebody can manage the household. True
    when nobody is left to, and it closed. The heir is as sure as `gone`, who was
    made a manager by `by`, and never surer (SPEC-17 §3.2)."""
    left = _all(session, household_id)
    usable = _usable(session, left)
    managers = [m for m in left if m.role == MANAGER]
    if any(m.user_id in usable and not waits(session, m) for m in managers):
        return False
    # The longest-standing member who can act. Never a managed account (D-286).
    # With none, a closed manager keeps it, and failing that a closed member.
    others = [m for m in left if not m.managed and m.role != MANAGER]
    heir = next((m for m in others if m.user_id in usable),
                None if managers else next(iter(others), None))
    if heir is not None:
        heir.role, heir.made_with, heir.manager_at = MANAGER, made_with, at
        heir.manager_by = heir.user_id if by == gone else by
        _log(session, heir.user_id, None, "household_manager_on")
        session.flush()
    elif not managers:
        for m in left:
            _log(session, m.user_id, None, "household_closed")
        _close(session, household_id)
        return True
    return False


def by_operator(session: Session, user, beside: str | None = None) -> str:
    """The way out when every manager waits and nobody is left to answer (SPEC-17
    §3.2): whoever runs the server says that this person manages the household.
    `beside`: for someone in none, the id of an account that is in it. No page does this:
    a member may have been planted too. The household's people in doubt are
    opened as well. Accounts are not: who manages the household says nothing about who is in
    one. They answer for each (`managed_accounts.to_answer`). Returns what is wrong, or ""."""
    _hold_account(session, user.id)
    if not _open_account(session, user):
        return f"{user.username}'s account is closed, or waiting to be deleted"
    me = _member(session, user.id)
    if me is None:
        other = _member(session, beside) if beside else None
        if other is None:
            return f"{user.username} isn't in a household"
        _lock(session, other.household_id)
        _join(session, user.id, other.household_id, MANAGER, joined_with=STEP)
        me = _member(session, user.id)
    else:
        _lock(session, me.household_id)
        me = _member(session, user.id)
        if me is None or me.managed:
            return f"{user.username} can't manage the household"
        me.role = MANAGER
        me.manager_by, me.manager_at = me.manager_by or user.id, me.manager_at or _now()
    me.made_with = me.joined_with = STEP
    session.flush()
    _mark(session, STEP, TravelerIdentity.household_id == me.household_id)
    _log(session, user.id, None, "household_manager_confirmed")
    session.commit()
    return ""


def _open_account(session: Session, user) -> bool:
    return session.query(User.id).filter(
        User.id == user.id, scope.usable_account()).first() is not None


def unclaimed(session: Session) -> list[TravelerIdentity]:
    """People without a login in no household and with nobody, for the operator. Not those
    of a closed account: it can be opened again, and must not find them somebody else's."""
    return with_nobody(session, [i for (i,) in session.query(TravelerIdentity.id).filter(
        TravelerIdentity.household_id.is_(None), TravelerIdentity.kind != "self",
        TravelerIdentity.generic.is_(False), scope.own_people(), scope.no_account())],
        closed_too=True)


def give_to(session: Session, user, traveler_id: int) -> str:
    """Whoever runs the server gives someone who has nobody to this account, who can
    then bring them into a household. Returns what is wrong, or ""."""
    _hold_account(session, user.id)
    if not _open_account(session, user):
        return f"{user.username}'s account is closed, or waiting to be deleted"
    try:
        person = _hold_person(session, traveler_id, TravelerIdentity.household_id.is_(None))
    except NotFound:
        person = None
    if person is None or person.id not in {t.id for t in unclaimed(session)}:
        return f"person {traveler_id} isn't one who has nobody"
    _out(session, person, user.id)
    _log(session, user.id, None, "household_person_handed_back")
    session.commit()
    return ""


def expire_due(session: Session) -> int:
    n = (session.query(HouseholdInvite).filter(HouseholdInvite.expires_at <= _now())
         .delete(synchronize_session=False))
    session.commit()
    return n
