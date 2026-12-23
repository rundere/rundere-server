"""Households: who is in one, who manages it, and invitations (SPEC-16, D-280).

A household groups accounts. It owns nothing and opens no trip. Its members are
people each other know (`scope.household_people`): their name and username can be
picked, no more. Being a manager gives no server rights, and being an admin gives
no rights here: nothing in this file looks at `is_admin`.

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

import hashlib
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import scope, trip_sharing
from app.models import (AccountEvent, Household, HouseholdInvite, HouseholdMember,
                        TravelerIdentity, User)

DAYS = 7                   # how long an invitation waits (§6)
MAX_LIVE = 20              # unexpired invitations, cancelled and answered ones included
MAX_NAME = 80
MANAGER, MEMBER = "manager", "member"
ACCEPTED, DECLINED = "accepted", "declined"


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


def _log(session: Session, user_id: str, actor_id: str | None, action: str) -> None:
    """In the log of the account it happened to. Never a name or what was typed:
    the row can outlive the other person's account."""
    session.add(AccountEvent(user_id=user_id, actor_id=actor_id, action=action))


def _lock(session: Session, household_id: str) -> bool:
    """Hold the household until the transaction ends, and read everything afresh
    after it. A write, not SELECT … FOR UPDATE, so SQLite serialises too. False
    when it has been closed."""
    found = session.query(Household).filter(Household.id == household_id).update(
        {"name": Household.name}, synchronize_session=False)
    session.expire_all()
    return bool(found)


def _member(session: Session, user_id: str) -> HouseholdMember | None:
    return session.get(HouseholdMember, user_id)


def _mine(session: Session, user, *, manage: bool = True) -> HouseholdMember:
    """The caller's membership, with the household locked."""
    found = scope.household_of(session, user)
    if found is None or not _lock(session, found.household_id):
        raise NotFound
    me = _member(session, user.id)
    if me is None:
        raise NotFound
    if manage and me.role != MANAGER:
        raise NotManager
    return me


def _other_managers(session: Session, me: HouseholdMember) -> int:
    """Managers besides this one who can act: not closed or on their way out."""
    return (session.query(HouseholdMember)
            .join(User, User.id == HouseholdMember.user_id)
            .filter(HouseholdMember.household_id == me.household_id,
                    HouseholdMember.role == MANAGER, HouseholdMember.user_id != me.user_id,
                    scope.usable_account()).count())


def _name(raw: str) -> str:
    name = (raw or "").strip()
    if not name or len(name) > MAX_NAME or not name.isprintable():
        raise Refused(f"Give the household a name of up to {MAX_NAME} characters.")
    return name


# ------------------------------------------------------------------ the household
def _join(session: Session, user_id: str, household_id: str, role: str) -> None:
    try:
        with session.begin_nested():
            session.add(HouseholdMember(user_id=user_id, household_id=household_id, role=role))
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
    _join(session, user.id, home.id, MANAGER)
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
    return sorted(({"user_id": m.user_id, "username": username, "name": name,
                    "manager": m.role == MANAGER} for m, username, name in rows),
                  key=lambda p: not p["manager"])


def _other(session: Session, me: HouseholdMember, user_id: str) -> HouseholdMember:
    them = _member(session, user_id)
    if them is None or them.household_id != me.household_id:
        raise NotFound
    return them


def name_manager(session: Session, user, user_id: str) -> None:
    them = _other(session, _mine(session, user), user_id)
    if them.role != MANAGER:
        them.role = MANAGER
        _log(session, them.user_id, user.id, "household_manager_on")
    session.commit()


def step_down(session: Session, user) -> None:
    me = _mine(session, user)
    if not _other_managers(session, me):
        raise Refused(_LAST)
    me.role = MEMBER
    _cancel_sent(session, me)
    _log(session, user.id, user.id, "household_manager_off")
    session.commit()


def remove(session: Session, user, user_id: str) -> None:
    """Take a member out. Not another manager: each manager decides that for
    themself, so neither parent can put the other out."""
    them = _other(session, _mine(session, user), user_id)
    if them.role == MANAGER:
        raise Refused("A manager can't be removed. They can step down or leave themself.")
    _end(session, them)
    _log(session, user_id, user.id, "household_removed")
    session.commit()


def leave(session: Session, user) -> None:
    me = _mine(session, user, manage=False)
    if me.role == MANAGER and not _other_managers(session, me):
        raise Refused(_LAST)
    _end(session, me)
    _log(session, user.id, user.id, "household_left")
    session.commit()


def close(session: Session, user) -> None:
    me = _mine(session, user)
    for m in _all(session, me.household_id):
        _log(session, m.user_id, user.id, "household_closed")
    _close(session, me.household_id)
    session.commit()


def _all(session: Session, household_id: str) -> list[HouseholdMember]:
    return (session.query(HouseholdMember)
            .filter(HouseholdMember.household_id == household_id)
            .order_by(HouseholdMember.joined_at, HouseholdMember.user_id).all())


def _close(session: Session, household_id: str) -> None:
    for m in _all(session, household_id):
        _end(session, m)
    # Kept until they expire, so a "no" also outlasts starting another household.
    _cancel(session, HouseholdInvite.household_id == household_id)
    session.query(Household).filter(Household.id == household_id).delete(
        synchronize_session=False)


def _end(session: Session, member: HouseholdMember) -> None:
    """The one way a membership ends, whoever ends it."""
    _cancel_sent(session, member)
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


# ------------------------------------------------------------------ inviting
def _cancel(session: Session, *where) -> int:
    return session.query(HouseholdInvite).filter(
        *where, HouseholdInvite.cancelled_at.is_(None)).update(
        {"cancelled_at": _now()}, synchronize_session=False)


def _cancel_sent(session: Session, member: HouseholdMember) -> None:
    """What a manager sent ends when they stop being one."""
    _cancel(session, HouseholdInvite.household_id == member.household_id,
            HouseholdInvite.created_by == member.user_id)


def _sent(me: HouseholdMember):
    """This household's invitations, and the manager's own from one they closed:
    starting another household resets neither the limit nor a "no"."""
    return or_(HouseholdInvite.household_id == me.household_id,
               HouseholdInvite.created_by == me.user_id)


def _room(session: Session, me: HouseholdMember) -> None:
    if session.query(HouseholdInvite).filter(_sent(me)).count() >= MAX_LIVE:
        raise Refused(f"A household can have {MAX_LIVE} invitations at a time. "
                      f"Each one ends after {DAYS} days.")


def _drop_expired(session: Session, me: HouseholdMember) -> None:
    session.query(HouseholdInvite).filter(
        _sent(me), HouseholdInvite.expires_at <= _now()).delete(synchronize_session=False)


def invite(session: Session, user, typed: str) -> None:
    """Invite the account this text names exactly, if there is one. Same row
    and same answer either way."""
    typed = (typed or "").strip()
    if not typed or len(typed) > 255 or not typed.isprintable():
        raise Refused("Type a username or an email address.")
    me = _mine(session, user)
    _drop_expired(session, me)
    target = trip_sharing.match_account(session, typed)
    target_id = target.id if target else None
    if target_id is not None:
        theirs = _member(session, target_id)
        if theirs is not None and theirs.household_id == me.household_id:
            target_id = None              # nothing to ask; the manager sees no difference
    row = (session.query(HouseholdInvite)
           .filter_by(household_id=me.household_id, typed=typed).one_or_none())
    if row is not None and row.cancelled_at is None and row.answer != ACCEPTED:
        # Already waiting. It is now this manager's too: the one who sent it
        # may not be able to act any more.
        row.created_by = user.id
        session.commit()
        return
    said_no = target_id is not None and session.query(HouseholdInvite).filter(
        _sent(me), HouseholdInvite.user_id == target_id,
        HouseholdInvite.answer == DECLINED).count() > 0
    if row is None:
        _room(session, me)
        row = HouseholdInvite(household_id=me.household_id, typed=typed)
        session.add(row)
    now = _now()
    row.created_by, row.user_id = user.id, target_id
    row.created_at, row.expires_at, row.cancelled_at = now, now + timedelta(days=DAYS), None
    row.answer = DECLINED if said_no else None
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
                                code_hash=_hash(code),
                                expires_at=_now() + timedelta(days=DAYS)))
    _log(session, user.id, user.id, "household_link_made")
    session.commit()
    return code


def waiting(session: Session, household_id: str) -> list[HouseholdInvite]:
    """The household's invitations as its managers see them. A declined one
    still shows."""
    return (session.query(HouseholdInvite)
            .filter(HouseholdInvite.household_id == household_id,
                    HouseholdInvite.cancelled_at.is_(None),
                    or_(HouseholdInvite.answer.is_(None), HouseholdInvite.answer == DECLINED),
                    HouseholdInvite.expires_at > _now())
            .order_by(HouseholdInvite.created_at, HouseholdInvite.id).all())


def cancel_invite(session: Session, user, invite_id: str) -> None:
    """Take an invitation back. The row stays until it expires, so that asking
    again doesn't undo a "no" (or the limit)."""
    me = _mine(session, user)
    row = session.get(HouseholdInvite, invite_id)
    if row is None or row.household_id != me.household_id:
        raise NotFound
    _cancel(session, HouseholdInvite.id == row.id)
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
                  & (HouseholdMember.role == MANAGER))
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


def accept(session: Session, user, invite_id: str) -> None:
    """Join. Saying yes twice is safe."""
    _hold_account(session, user.id)
    row = _for_me(session, user, invite_id)
    current = _member(session, user.id)
    if (current is not None and row.answer == ACCEPTED
            and current.household_id == row.household_id):
        return
    if _open(session, HouseholdInvite.id == row.id).first() is None:
        raise Refused("That invitation has ended. Ask for a new one.")
    if current is not None:
        raise Refused(_ALREADY)
    _join(session, user.id, row.household_id, MEMBER)
    row.answer = ACCEPTED
    _log(session, user.id, user.id, "household_joined")
    session.commit()


def decline(session: Session, user, invite_id: str) -> None:
    """Say no, to every way this household asked. The managers aren't told."""
    row = _for_me(session, user, invite_id)
    session.query(HouseholdInvite).filter(
        HouseholdInvite.household_id == row.household_id, HouseholdInvite.user_id == user.id,
        HouseholdInvite.answer.is_(None)).update({"answer": DECLINED}, synchronize_session=False)
    session.commit()


# ------------------------------------------------------------------ housekeeping
def account_deleted(session: Session, user_id: str) -> dict[str, int]:
    """What deleting an account does here (§6), in the purge's transaction.
    Returns how many rows went, by table."""
    gone = {}
    me = _member(session, user_id)
    if me is not None and _lock(session, me.household_id):
        home_id = me.household_id
        _end(session, _member(session, user_id))
        gone["household_members"] = 1
        left = _all(session, home_id)
        if not any(m.role == MANAGER for m in left):
            # The longest-standing member, one who can act if there is one.
            # Never a managed account (D-286).
            usable = {u for (u,) in session.query(User.id).filter(
                User.id.in_([m.user_id for m in left]), scope.usable_account())}
            heirs = sorted((m for m in left if not m.managed),
                           key=lambda m: m.user_id not in usable)
            if heirs:
                heirs[0].role = MANAGER
                _log(session, heirs[0].user_id, None, "household_manager_on")
            else:
                for m in left:
                    _log(session, m.user_id, None, "household_closed")
                _close(session, home_id)
                gone["households"] = 1
    gone["household_invites"] = session.query(HouseholdInvite).filter(
        HouseholdInvite.created_by == user_id).delete(synchronize_session=False)
    # One sent to them stays, without the link, until it expires: its going
    # would tell the managers there was an account.
    session.query(HouseholdInvite).filter(HouseholdInvite.user_id == user_id).update(
        {"user_id": None}, synchronize_session=False)
    session.flush()
    return gone


def expire_due(session: Session) -> int:
    n = (session.query(HouseholdInvite).filter(HouseholdInvite.expires_at <= _now())
         .delete(synchronize_session=False))
    session.commit()
    return n
