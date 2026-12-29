"""Run·dere — sharing a trip with someone on another server: the host's side
(SPEC-14 §3, §5, D-271 to D-274).

A link is a person on a trip, not an account. The owner makes an invitation, the
other person's server trades its code for a credential it made itself, and that
credential then reads one trip (app/link_routes.py answers it, app/link_payload.py
writes the document). This module holds the rows and the rules.

**Secrets.** The code and the credential are 256 random bits. Only their hashes
are kept, and rows are found by hash, so nothing compares a secret. Neither is
ever logged, put in an error, or written to `account_events`.

**One answer for every bad code**: `None` here, a 404 there. Wrong, used, expired,
cancelled and "nobody can manage this trip now" look alike.

**An ended link** keeps its credential's hash and the date, nothing else
(`end`), so its server is told 410 and deletes its copy.
"""
from __future__ import annotations

import hashlib
import re
import secrets
import unicodedata
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import demo, scope
from app.auth import RateLimiter
from app.config import settings
from app.models import (AccountEvent, TravelerIdentity, Trip, TripActivity,
                        TripActivityTraveler, TripLink, TripTraveler, User)

VIEWER, TRAVELLER = "viewer", "traveller"
CODE_DAYS = 7                    # how long an invitation can be used
REMEMBER_DAYS = 365              # how long an ended link still answers 410
MAX_PER_TRIP = 50                # links and invitations together
MAX_ITEMS = 2000                 # timeline items a linked trip can have (§7)
MAX_TAGS = 5000                  # "who it is for", over all of its items (§4)
NAME_MAX = 128
SEEN_EVERY = timedelta(hours=1)
SECRET = re.compile(r"[A-Za-z0-9_-]{43}")          # 256 bits, base64url

# Invitations emailed per person. The words are fixed, but the address is theirs
# to choose, so this can't become a way to send mail in bulk.
email_limiter = RateLimiter(20, 24 * 3600)


class Refused(Exception):
    """Told to the owner."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def digest(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def hosting() -> bool:
    """Can trips here be shared with other servers (§8)? With sign-in off nobody
    owns a trip, so nobody could share one or take it back."""
    return bool(settings.links_host and settings.auth_required and not demo.enabled()
                and settings.public_base_url.lower().startswith("https://"))


def _event(session: Session, trip, link, action: str, actor_id: str | None) -> None:
    """In the owner's own log. Never the other person's words, or a secret."""
    about = trip.owner_id or link.created_by
    if about:
        session.add(AccountEvent(user_id=about, actor_id=actor_id, action=action,
                                 detail=link.role))


# --------------------------------------------------------------------------- the owner
def can_control(user, trip) -> bool:
    """Whoever decides who sees the trip decides its links, and only they are shown
    them: a link names a person and their server (§5.3)."""
    return scope.can_share_trip(user, trip) and not demo.read_only()


# --------------------------------------------------------------------------- pausing
# `TripLink.made_with` (SPEC-17 §3.2). NULL is a password alone.
STEP, PAUSED = "step", "paused"


def _answers_for(session: Session, link, trip) -> User | None:
    """Whose say the link is: the trip's owner, or for an ownerless trip whoever
    made it."""
    return session.get(User, trip.owner_id or link.created_by or "")


def paused(session: Session, link, trip) -> bool:
    """Every reason a link waits though nobody ended it (D-290, SPEC-14 §5.4). Its
    server gets a 404 and keeps its copy, and an invitation can't be used.

    - Nobody could take the trip back (`scope.has_manager`).
    - It was made with only a password, and now a second step stands between that
      password and the trip (SPEC-17 §3.2): the server requires one, or the person
      has their own. It waits until they say it was them."""
    if not scope.has_manager(session, trip):
        return True
    return link.made_with != STEP and (link.made_with == PAUSED
                                       or _step_matters(session, _answers_for(session, link, trip)))


def _step_matters(session: Session, person) -> bool:
    from app import second_step
    return second_step.required(session) or (person is not None
                                             and second_step.has_proven(session, person))


def step_proven(session: Session, user) -> None:
    """This person's second step shows it's them from now on: what only their
    password made ends if nobody has used it, and waits for them if somebody has.
    The caller commits."""
    own = session.query(Trip.id).filter(Trip.owner_id == user.id)
    ownerless = session.query(Trip.id).filter(Trip.owner_id.is_(None))
    theirs = (TripLink.made_with.is_(None), TripLink.ended_at.is_(None), or_(
        TripLink.trip_id.in_(own),
        (TripLink.created_by == user.id) & TripLink.trip_id.in_(ownerless)))
    session.query(TripLink).filter(*theirs, TripLink.joined_at.is_(None)).delete(
        synchronize_session=False)
    session.query(TripLink).filter(*theirs).update({"made_with": PAUSED},
                                                   synchronize_session=False)


def reviewable(session: Session, user) -> list[tuple[TripLink, Trip]]:
    """The links and usable invitations this person answers for. An ownerless trip's
    is any admin's, once it waits: whoever made it may be gone."""
    rows = (session.query(TripLink, Trip).join(Trip, Trip.id == TripLink.trip_id)
            .filter(_live(), or_(Trip.owner_id == user.id, Trip.owner_id.is_(None)))
            .order_by(Trip.name, TripLink.created_at, TripLink.id).all())
    return [(link, trip) for link, trip in rows if can_control(user, trip)
            and (trip.owner_id or link.created_by == user.id or paused(session, link, trip))]


def keep(session: Session, link_ids: list[str]) -> None:
    """The person says these are theirs. The caller has checked who asks, and commits."""
    if link_ids:
        session.query(TripLink).filter(TripLink.id.in_(link_ids), TripLink.ended_at.is_(None)
                                       ).update({"made_with": STEP}, synchronize_session=False)


def _live():
    return TripLink.ended_at.is_(None) & or_(TripLink.joined_at.isnot(None),
                                             TripLink.code_expires_at > _now())


def listing(session: Session, trip) -> list[TripLink]:
    """The trip's links and the invitations that can still be used."""
    return (session.query(TripLink).filter(TripLink.trip_id == trip.id, _live())
            .order_by(TripLink.created_at, TripLink.id).all())


def travellers(session: Session, trip) -> list[TravelerIdentity]:
    """Who a traveller's link can belong to: people on the roster with no login
    here, and no link yet. Someone with an account opens the trip by signing in."""
    linked = session.query(TripLink.traveler_id).filter(
        TripLink.trip_id == trip.id, TripLink.traveler_id.isnot(None),
        TripLink.joined_at.isnot(None))
    accounts = session.query(User.traveler_id).filter(User.traveler_id.isnot(None))
    return (session.query(TravelerIdentity)
            .join(TripTraveler, TripTraveler.traveler_id == TravelerIdentity.id)
            .filter(TripTraveler.trip_id == trip.id, TravelerIdentity.kind != "self",
                    TravelerIdentity.id.notin_(accounts), TravelerIdentity.id.notin_(linked))
            .order_by(TravelerIdentity.display_name, TravelerIdentity.id).all())


def lock(session: Session, trip_id: str) -> bool:
    """Hold the trip until the caller commits, so that inviting, counting to the
    limit, a new owner and a deletion happen one after another. False when the trip
    is gone. An UPDATE, because SQLite has no row locks and ignores FOR UPDATE; it
    changes nothing, `updated_at` included."""
    return bool(session.execute(text("UPDATE trips SET id = id WHERE id = :id"),
                                {"id": trip_id}).rowcount)


def _name(typed) -> str:
    name = " ".join((typed or "").split())
    if not name or len(name) > NAME_MAX or not name.isprintable():
        raise Refused("Type a name for the person you're inviting.")
    return name


class SamePerson(Refused):
    """Someone of that name was on the trip before. Whether this is them is the owner's to
    say: the link would read their costs and be credited with their changes (D-298)."""

    def __init__(self, name: str):
        super().__init__(f"{name} was on this trip before, and is still on its costs or its "
                         "changes. Say that this is the same person, or use another name.")
        self.name = name


def _left_something(session: Session, trip, traveler_id: int) -> bool:
    from app import link_edits
    from app.models import TripExpense, TripExpenseShare
    return bool(session.query(TripExpense.id).outerjoin(
        TripExpenseShare, TripExpenseShare.expense_id == TripExpense.id).filter(
        TripExpense.trip_id == trip.id, or_(TripExpense.payer_id == traveler_id,
                                            TripExpenseShare.traveler_id == traveler_id)).first()
    ) or link_edits.credited(session, traveler_id, trip.id)


def _traveller(session: Session, user, trip, traveler_id: int | None, name,
               same: bool = False) -> TravelerIdentity:
    """The traveller this invitation is for, on the roster by the end of this.

    Not `who.quick_add_guest`: that takes anyone of the same name it can see, who
    may have a login, and being on the roster would open the trip to them (D-199)."""
    from app.trips import who
    free = {t.id: t for t in travellers(session, trip)}
    if traveler_id is not None:
        if traveler_id not in free:
            raise Refused("Pick someone on this trip who has no account here and no link yet.")
        # Someone chosen and another name typed: a guess could invite the wrong person.
        if name and name.strip() and _name(name) != free[traveler_id].display_name:
            raise Refused("Choose someone from the list or type a new name, not both.")
        return free[traveler_id]
    name = _name(name)
    # Names are unique among a person's own people (D-265), but someone in their
    # household can have the same one (SPEC-16 §6). A guess could invite the wrong one.
    several = f"There is more than one {name}. Put the right one on the trip and pick them here."
    here = [t for t in free.values() if t.display_name == name]
    if len(here) > 1:
        raise Refused(several)
    if here:
        return here[0]
    # Of their own people: a name on a trip they joined elsewhere isn't theirs, and goes
    # with that link (SPEC-14 §6.1).
    mine = (session.query(TravelerIdentity).filter_by(owner_id=user.id, display_name=name)
            .filter(scope.own_people()).all())
    if len(mine) > 1:
        raise Refused(several)
    ident = mine[0] if mine else None
    if ident is not None:
        on_trip = session.get(TripTraveler, {"trip_id": trip.id, "traveler_id": ident.id})
        if on_trip is not None or ident.kind == "self" or who.with_login(session, [ident.id]):
            raise Refused(f"{name} already has an account or a link here. "
                          "Use another name, or remove their link first.")
        if not same and _left_something(session, trip, ident.id):
            raise SamePerson(name)
    else:
        ident = TravelerIdentity(display_name=name, kind="guest", generic=True, owner_id=user.id)
        session.add(ident)
        session.flush()
    who.add_to_roster(session, trip.id, ident)
    return ident


def invite(session: Session, user, trip, *, role: str, name: str | None = None,
           traveler_id: int | None = None, details: bool = False,
           same: bool = False) -> tuple[TripLink, str]:
    """(the link, its code). The code is returned once and never again. A second
    invitation for the same person takes the place of their unused first one. `same`: yes,
    this is who `SamePerson` asks about. The caller has checked `can_control`."""
    if not hosting():
        raise Refused("This server doesn't share trips with other servers.")
    if role not in (VIEWER, TRAVELLER):
        raise Refused("Choose whether they can view the trip or are travelling on it.")
    if session.query(TripActivity).filter(TripActivity.trip_id == trip.id).count() > MAX_ITEMS:
        raise Refused(f"A trip shared with another server can have {MAX_ITEMS} timeline "
                      "items at most.")
    tags = session.query(TripActivityTraveler).join(
        TripActivity, TripActivity.id == TripActivityTraveler.activity_id).filter(
        TripActivity.trip_id == trip.id).count()
    if tags > MAX_TAGS:
        raise Refused("Too many of this trip's items are marked for some of its people only to "
                      f"share it with another server ({MAX_TAGS} names at most).")
    try:
        gone = not lock(session, trip.id)
        if not gone:
            session.refresh(trip)        # it may have got an owner while this waited
        if gone or not can_control(user, trip):
            raise Refused("You can't share this trip any more.")
        unused = [r for r in session.query(TripLink).filter(
            TripLink.trip_id == trip.id, TripLink.joined_at.is_(None)).all()]
        if role == TRAVELLER:
            who_for = _traveller(session, user, trip, traveler_id, name, same)
            name, traveler_id, details = who_for.display_name, who_for.id, True
            old = [r for r in unused if r.traveler_id == traveler_id]
        else:
            name, traveler_id = _name(name), None
            old = [r for r in unused if r.role == VIEWER and r.name.lower() == name.lower()]
        for r in old:
            _discard(session, r.id)
        if len(listing(session, trip)) >= MAX_PER_TRIP:
            raise Refused(f"A trip can have {MAX_PER_TRIP} links to other servers at most.")
        from app import second_step
        passed = second_step.proven_session(session, user, user.passed_second_step)
        if not passed and _step_matters(session, user):
            raise Refused("Sign in with your second step to invite someone from another server.")
        code = secrets.token_urlsafe(32)
        link = TripLink(trip_id=trip.id, role=role, details=bool(details), name=name,
                        traveler_id=traveler_id, code_hash=digest(code),
                        code_expires_at=_now() + timedelta(days=CODE_DAYS), created_by=user.id,
                        made_with=STEP if passed else None)
        session.add(link)
        session.flush()
        _event(session, trip, link, "link_invited", user.id)
        session.commit()
    except Refused:
        session.rollback()
        raise
    except IntegrityError:               # the same person, invited twice at once
        session.rollback()
        raise Refused("They were just invited in another window. Check the list.") from None
    if (mail := owner_mail(session, link, trip, joined=False)) is not None:
        tell(mail)
    return link, code


_told = RateLimiter(20, 24 * 3600)          # so a thief can't bury a mailbox in these


def owner_mail(session: Session, link, trip, *, joined: bool) -> tuple[str, str, str] | None:
    """The mail that tells whoever answers for the trip that it is going to another
    server: someone with only their password could be sending it (SPEC-17 §3.2). The
    trip's name and nothing else of it. Not to an address in doubt."""
    from app import second_step
    from app.link_payload import header
    person = _answers_for(session, link, trip)
    if (person is None or not second_step.link_reaches(person)
            or second_step.email_doubted(person) or not _told.allow(person.id)):
        return None
    name = _for_mail(header(trip)["name"])
    trip_name = f"your trip \"{name}\"" if name else "one of your trips"
    what = (f"Someone on another Run·dere server joined {trip_name}. A copy of it is on their "
            "server now." if joined else
            f"An invitation to {trip_name} was made for someone on another Run·dere server. It "
            f"works once, for {CODE_DAYS} days.")
    return (person.email,
            "Someone joined your trip from another server" if joined
            else "Your trip was shared with another server",
            f"{what}\n\nAccount: {person.username}\n\nIf this wasn't you, remove it on the trip's "
            "Sharing tab and change your password"
            f"{'' if person.auth_source == 'local' else ' at your sign-in provider'}.")


def tell(mail: tuple[str, str, str]) -> None:
    from app.email import send_email
    send_email(*mail)


def url(code: str) -> str:
    """After the `#`, so no browser sends it and no server logs it (§3)."""
    return f"{settings.public_base_url.rstrip('/')}/join#{code}"


def _one_address(to: str) -> bool:
    """One plain address: nothing that adds a recipient or a header, and nothing a
    mail header reads as a comment, a group, a quoted name or an encoded word."""
    name, at, host = to.partition("@")
    return (len(to) <= 254 and to.isprintable() and not any(c in ' ,;:<>"()[]\\' for c in to)
            and "=?" not in to and bool(name and at) and "@" not in host
            and "." in host and all(host.split(".")))


def check_email(user, to: str) -> str:
    """Before the invitation is made, so a typing mistake doesn't cost one."""
    from app.email import email_configured
    to = (to or "").strip()
    if not to:
        return ""
    if not email_configured():
        raise Refused("This server can't send email. Copy the link instead.")
    if not _one_address(to):
        raise Refused("That email address doesn't look right.")
    if not email_limiter.allow(user.id):
        raise Refused("You've emailed a lot of invitations today. Copy the link instead.")
    return to


# What a mail app may turn into something to press, or a reader into an address to type:
# a scheme, a host name, an email address, a phone number. Tested on `_plainest` text. The
# Japanese middle dot and the Arabic zeros are ordinary in names and dates, so they count
# as dots only in front of a Latin letter or digit.
_PRESSABLE = re.compile(r"://|//|[^\W\d_]:\S|@|\.\w|[\u30fb\u0660\u06f0][A-Za-z0-9]"
                        r"|(?:\d[\s().+-]{0,3}){9}")
# Dots of other scripts, and dots set higher, that pass for a full stop.
_DOTS = dict.fromkeys(map(ord, (
    "\u3002\u06d4\ua4f8\ua4fa\ua4fb\u0701\u0702\u1803\u2cf9\u2e3c\ua60e\U00010a50\U0001d16d"
    "\u00b7\u1427\u16eb\u2022\u2027\u2219\u22c5\u2e31\u2e33\ua78f\U00010101")), ".")
# Letters and a symbol that show as nothing. Unicode's other ignorable characters are
# marks (M*) or formats and unassigned (C*).
_BLANK = "\u115f\u1160\u2800"


def _plainest(text: str) -> str:
    """The text without what hides an address from a test: other forms of the same
    character (NFKC), marks set on it, characters nobody sees, dots that aren't "."."""
    split = unicodedata.normalize("NFD", unicodedata.normalize("NFKC", text))
    return unicodedata.normalize("NFKC", "".join(
        c for c in split if c not in _BLANK and unicodedata.category(c)[0] not in "MC"
    ).translate(_DOTS))


def _for_mail(name: str | None) -> str | None:
    """A name someone typed, for a mail this server sends to a stranger in its own
    name. None, so left out, when it holds anything that looks like an address, and
    when in doubt: taken apart it would still be somebody else's message."""
    shown = " ".join("".join(c if c.isprintable() else " " if c.isspace() else ""
                             for c in name or "").split())
    return None if _PRESSABLE.search(_plainest(shown)) else shown or None


def send(session: Session, to: str, trip, link, code: str) -> bool:
    """Email the invitation: the link, who invites and the trip's name (§3). The
    address isn't kept. The subject is always the same."""
    from app.email import send_email
    from app.link_payload import header
    who = _for_mail(inviter(session, trip, link)) or "Someone"
    name = _for_mail(header(trip)["name"])
    return send_email(to, "You're invited to a trip on Run·dere", (
        f"{who} invites you to " + (f"the trip \"{name}\"" if name else "a trip") + ".\n\n"
        f"Open this link to see it on your own Run·dere server:\n\n{url(code)}\n\n"
        f"It works once, for {CODE_DAYS} days. If you weren't expecting it, ignore this email."))


def set_details(session: Session, trip, link_id: str, details: bool) -> bool:
    """Send item notes and booking references, or stop. For a viewer: a traveller's
    link always has them (§4). False when there is no such link."""
    n = session.query(TripLink).filter(
        TripLink.id == link_id, TripLink.trip_id == trip.id, TripLink.role == VIEWER,
        _live()).update({"details": bool(details)}, synchronize_session=False)
    session.commit()
    return bool(n)


def remove(session: Session, user, trip, link_id: str) -> None:
    """Cancel an invitation or remove a link. The same button for both, so a Join
    that arrives at the same moment is ended too. Safe to repeat."""
    link = (session.query(TripLink).filter_by(id=link_id, trip_id=trip.id).one_or_none())
    if link is None:
        return
    end(session, TripLink.id == link_id, TripLink.trip_id == trip.id)
    _event(session, trip, link, "link_removed", user.id)
    session.commit()


# --------------------------------------------------------------------------- the end of a link
def _discard(session: Session, link_id: str) -> None:
    session.query(TripLink).filter(TripLink.id == link_id, TripLink.joined_at.is_(None)).delete(
        synchronize_session=False)


def end(session: Session, *where) -> None:
    """End the links `where` picks: delete an invitation nobody used, and reduce a
    joined link to its credential's hash and the date. In that order: a Join that
    commits in between leaves the first and is caught by the second. The caller
    commits."""
    session.flush()
    session.query(TripLink).filter(*where, TripLink.joined_at.is_(None),
                                   TripLink.ended_at.is_(None)).delete(synchronize_session=False)
    session.query(TripLink).filter(*where, TripLink.ended_at.is_(None)).update({
        "ended_at": _now(), "trip_id": None, "role": None, "details": False, "name": None,
        "traveler_id": None, "code_hash": None, "code_expires_at": None, "guest_name": None,
        "guest_server_id": None, "guest_server": None, "created_by": None, "joined_at": None,
        "made_with": None,
        "last_seen_at": None}, synchronize_session=False)


def owner_changed(session: Session, trip_id: str) -> None:
    """The trip has a new owner. Its links go on, for them to keep or remove. An
    invitation still in someone's mailbox was the last owner's to give. The caller
    commits."""
    session.flush()
    session.query(TripLink).filter(TripLink.trip_id == trip_id,
                                   TripLink.joined_at.is_(None)).delete(synchronize_session=False)
    session.query(TripLink).filter(TripLink.trip_id == trip_id).update(
        {"created_by": None}, synchronize_session=False)


def tidy(session: Session) -> None:
    """Daily: invitations that ran out, codes that can't be retried any more, and
    ended links whose server has had a year to ask."""
    now = _now()
    session.query(TripLink).filter(TripLink.joined_at.is_(None), TripLink.ended_at.is_(None),
                                   TripLink.code_expires_at <= now).delete(
        synchronize_session=False)
    session.query(TripLink).filter(TripLink.joined_at.isnot(None),
                                   TripLink.code_expires_at <= now).update(
        {"code_hash": None, "code_expires_at": None}, synchronize_session=False)
    session.query(TripLink).filter(
        TripLink.ended_at <= now - timedelta(days=REMEMBER_DAYS)).delete(synchronize_session=False)
    from app import link_edits
    link_edits.tidy(session)
    session.commit()


# --------------------------------------------------------------------------- the other server
def inviter(session: Session, trip, link) -> str | None:
    """The name of whoever invites, as a traveller. Never a username (§4)."""
    user = session.get(User, link.created_by or trip.owner_id or "")
    me = (session.get(TravelerIdentity, user.traveler_id)
          if user is not None and user.traveler_id is not None else None)
    return me.display_name[:NAME_MAX] if me is not None else None


def open_trip(session: Session, link) -> Trip | None:
    """The link's trip, unless the link is paused."""
    trip = session.get(Trip, link.trip_id) if link.trip_id else None
    return trip if trip is not None and not paused(session, link, trip) else None


def _usable(session: Session, link) -> Trip | None:
    """The trip an unused invitation leads to. Not when whoever made it no longer
    decides who sees the trip (an admin who isn't one any more, a closed account), nor
    when its traveller was given an account here meanwhile: they sign in instead."""
    from app.trips import who
    trip = open_trip(session, link)
    maker = session.query(User).filter(User.id == link.created_by,
                                       scope.usable_account()).one_or_none()
    if trip is None or not scope.can_share_trip(maker, trip) or (link.traveler_id is not None
                        and who.with_login(session, [link.traveler_id])):
        return None
    return trip


def preview(session: Session, code: str) -> tuple[TripLink, Trip] | None:
    """What an invitation is for. Changes nothing: mail scanners open links."""
    link = session.query(TripLink).filter(
        TripLink.code_hash == digest(code), TripLink.credential_hash.is_(None),
        TripLink.code_expires_at > _now()).one_or_none()
    trip = _usable(session, link) if link is not None else None
    return (link, trip) if trip is not None else None


def join(session: Session, code: str, credential: str, *, name: str | None,
         server_id: str, server: str | None) -> tuple[TripLink, Trip, bool] | None:
    """Trade a code for a credential. One conditional UPDATE decides who gets it, so
    of two requests at once one wins, on Postgres and SQLite. The same code with the
    same credential succeeds again: the answer to the first may be lost."""
    now, code_hash, credential_hash = _now(), digest(code), digest(credential)
    # A guess is only a read: it never waits for, or takes, SQLite's one write lock.
    # The rollback lets go of what was read, which the UPDATE must not depend on.
    known = session.query(TripLink.id).filter(TripLink.code_hash == code_hash).first()
    session.rollback()
    if known is None:
        return None
    try:
        first = session.query(TripLink).filter(
            TripLink.code_hash == code_hash, TripLink.credential_hash.is_(None),
            TripLink.code_expires_at > now).update({
                "credential_hash": credential_hash, "joined_at": now, "guest_name": name,
                "guest_server_id": server_id, "guest_server": server},
            synchronize_session=False)
    except IntegrityError:               # a credential that is, or was, another link's
        session.rollback()
        return None
    link = session.query(TripLink).filter(
        TripLink.code_hash == code_hash, TripLink.credential_hash == credential_hash,
        TripLink.code_expires_at > now).one_or_none()
    trip = (_usable if first else open_trip)(session, link) if link is not None else None
    if trip is None:
        session.rollback()
        return None
    if first:
        _event(session, trip, link, "link_joined", None)
    session.commit()
    return link, trip, bool(first)


def find(session: Session, credential: str) -> TripLink | None:
    """The link a credential belongs to, ended ones included."""
    return session.query(TripLink).filter(
        TripLink.credential_hash == digest(credential)).one_or_none()


def seen(session: Session, link) -> None:
    now = _now()
    n = session.query(TripLink).filter(
        TripLink.id == link.id, TripLink.ended_at.is_(None),
        or_(TripLink.last_seen_at.is_(None), TripLink.last_seen_at <= now - SEEN_EVERY)).update(
        {"last_seen_at": now}, synchronize_session=False)
    if n:
        session.commit()


def leave(session: Session, link) -> None:
    """The guest leaves. They stay on the roster, as a name: who travelled is the
    owner's to say."""
    trip = session.get(Trip, link.trip_id) if link.trip_id else None
    if trip is not None:
        _event(session, trip, link, "link_left", None)
    end(session, TripLink.id == link.id)
    session.commit()
