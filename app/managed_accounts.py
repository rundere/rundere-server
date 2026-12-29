"""Managed accounts: ones a household's managers make and look after (SPEC-16 §4.1,
D-286, D-299).

A manager makes an account for someone in the household, such as a child. The
household's managers can then make it a new sign-in link, turn it off and on, end its
sessions, clear a lost second step, delete it and release it, and view the trips it
owns (`scope.managed_owner_ids`). They do none of that to an account that joined by
invitation, and no path here or elsewhere makes an existing account managed: only
`create` writes `managed`, on a row it makes together with the account.

**No manager types or sees a password.** They hand over a one-time link, and whoever
opens it chooses the password. That could be the manager, so a link is never quiet:
the account is signed out everywhere, it is in the account's log, and the account and
the other managers are mailed.

**Only where Run·dere's own sign-in is used.** `closed_here` goes by the address the
request came to and `takes_password` by the account. Both are asked when a link is made
and again when it is used, whoever asks: being an admin changes neither.

**What only a password did waits** for the manager's second step, as managers and people
brought in do (SPEC-17 §3.2): `scope.managed_in_doubt`, asked for every credential by
`second_step.passes`.

Every change holds the accounts, then the household (`_theirs`), and reads afresh. The
link's secret is shown once, kept only as a hash, and is never in a log line, an account
event or an address the server receives.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta

from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import authn, household_sharing, households, scope, second_step
from app import account_deletion as deletion
from app.auth import RateLimiter
from app.config import settings
from app.households import (MEMBER, PAUSED, REFUSED, STEP, NotFound, NotManager, Refused, _hold_account,
                            _is, _lock, _log, _member, _now, _tell, _tell_managers)
from app.models import (AccountDeletion, AccountEvent, HouseholdMember, PasswordResetToken,
                        ServerSetting, TravelerIdentity, User)

MAX_ACCOUNTS = 10                 # in a household, and made in 30 days (`_room`)
LINK_HOURS = 24                   # as a setup link an admin hands over
MAX_USERNAME = 64                 # users.username
SETTING = "household_accounts"

_tries = RateLimiter(settings.login_rate_limit, settings.login_rate_window_seconds)
_links = RateLimiter(10, 24 * 3600)      # links a manager makes: each one is mailed

_CONFIRM_FIRST = ("That account waits until a manager has said it's right. See Account, "
                  "Who can reach your trips.")
BAD_LINK = "That link doesn't work any more. Ask a manager of your household for a new one."


# ------------------------------------------------------------------ where, and by whom
def server_allows(session: Session) -> bool:
    """Has an admin let household managers create accounts? Off until they do: otherwise
    anyone with an account could make more where sign-up is closed."""
    row = session.get(ServerSetting, SETTING, populate_existing=True)
    return row is not None and row.value == "1"


def set_server_allows(session: Session, admin: User, on: bool) -> None:
    second_step._put(session, SETTING, "1" if on else "0", admin)
    second_step.audit(session, admin, "household_accounts_" + ("on" if on else "off"), admin)
    session.commit()
    second_step._tell_admins(session, f"{admin.username} turned "
                             f"{'on' if on else 'off'} “Household managers can create accounts”.")


def available() -> bool:
    from app import demo
    return bool(settings.auth_required) and not demo.enabled()


def closed_here(request) -> str:
    """Why Run·dere's own sign-in isn't used for this request, or "". Then a manager can
    make neither an account nor a link, admin or not, and a link isn't taken either."""
    from app import oidc
    if not available():
        return "Accounts can't be made on this server."
    if settings.auth_proxy_header_trust:
        return ("A sign-in proxy decides who signs in to this server, so accounts and sign-in "
                "links can't be made in Run·dere.")
    if oidc.forced_on(request):
        return (f"On this address everyone signs in with {settings.oidc_display_name}, so accounts "
                "and sign-in links can't be made or used here.")
    return ""


def takes_password(account: User) -> bool:
    """Does Run·dere hold this account's sign-in? Not once a provider has vouched for it,
    also when an admin turned its old password back on: that is between the two of them."""
    return account.auth_source == "local" and not account.external_subject


def cannot_create(session: Session, user, request) -> str:
    """Why this manager can't create an account now, or "". For the page and `create`."""
    if closed := closed_here(request):
        return closed
    person = session.get(User, user.id)
    if not (server_allows(session) or (person is not None and person.is_admin)):
        return ("Whoever looks after this server hasn't let household managers create accounts. "
                "Ask an admin to turn it on under Users.")
    return ""


def _shows_its_them(session: Session, user) -> None:
    """Once a manager has a second step, or the server requires one, what lets somebody
    into an account takes a session that passed it (SPEC-17 §3.1)."""
    if problem := second_step.not_proven(session, user, need_step=second_step.required(session)):
        raise Refused(problem)


# ------------------------------------------------------------------ holding
def _admins_first(session: Session, user) -> None:
    """An admin's own row is held with the other admins', before any other account."""
    person = session.get(User, user.id)
    if person is not None and person.is_admin:
        deletion.lock_admins(session)


def _hold(session: Session, user, *ids: str) -> None:
    """The accounts, in one order, before the household (as deleting one does)."""
    _admins_first(session, user)
    for i in sorted({user.id, *ids}):
        _hold_account(session, i)


def _theirs(session: Session, user, user_id: str) -> tuple[HouseholdMember, User]:
    """An account this person manages, with both and the household held. An account that
    joined by invitation is as missing here as a stranger's."""
    _hold(session, user, user_id)
    me = households._mine(session, user)
    them = _member(session, user_id)
    if them is None or not them.managed or them.household_id != me.household_id:
        raise NotFound
    account = session.get(User, user_id)
    if account is None or account.is_admin:
        raise NotFound
    return them, account


def hold_all(session: Session, user) -> list[str]:
    """Before a household closes: the managed accounts in it, held."""
    me = _member(session, user.id)
    ids = [i for (i,) in session.query(HouseholdMember.user_id).filter(
        HouseholdMember.household_id == me.household_id,
        HouseholdMember.managed.is_(True))] if me is not None else []
    _hold(session, user, *ids)
    return ids


# ------------------------------------------------------------------ creating
def _username(raw: str) -> str:
    name = (raw or "").strip()
    if not name or len(name) > MAX_USERNAME or not name.isprintable() or any(
            c.isspace() or c in "@/\\#?" for c in name):
        raise Refused(f"Give a username of up to {MAX_USERNAME} characters, without spaces, @ or "
                      "slashes.")
    return name


def _room(session: Session, home_id: str, user_id: str) -> None:
    """Ten in the household, and ten made in 30 days by it or by this manager: releasing
    or deleting one, or starting another household, makes no room for more."""
    live = session.query(HouseholdMember.user_id).filter(
        HouseholdMember.household_id == home_id, HouseholdMember.managed.is_(True)).count()
    made = session.query(AccountEvent.id).filter(
        AccountEvent.action == "household_account_created",
        AccountEvent.at > _now() - timedelta(days=30),
        or_(AccountEvent.actor_id == user_id,
            AccountEvent.detail == f"household:{home_id}")).count()
    if live >= MAX_ACCOUNTS:
        raise Refused(f"A household can have {MAX_ACCOUNTS} managed accounts.")
    if made >= MAX_ACCOUNTS:
        raise Refused(f"A household can make {MAX_ACCOUNTS} accounts in 30 days.")


def create(session: Session, user, request, *, username: str, name: str = "", email: str = "",
           person_id: int | None = None) -> tuple[str, str]:
    """An account for someone in the household: a new person, or one without a login who
    is already in it (`person_id`), whose traveller becomes the account's. Returns its id
    and the secret of its first sign-in link.

    A username that is taken has to be said (D-250), and nothing else about other
    accounts is: an address somebody has is left off without a word, and the page says
    beforehand that this can happen."""
    if not available():
        raise NotFound
    username, email = _username(username), (email or "").strip()
    if email and (problem := authn.email_problem(email)) is not None:
        raise Refused(problem)
    askers: list[str] = []
    if person_id is None:
        name = households._person_name(name)
        _hold(session, user)
    else:
        _admins_first(session, user)
        askers = households._hold_askers(session, person_id, user.id)
    me = households._mine(session, user)
    home_id = me.household_id
    if why := cannot_create(session, user, request):
        raise Refused(why)
    _shows_its_them(session, user)
    if not _tries.allow(user.id):
        raise Refused("That's too many tries. Wait a while, then try again.")
    _room(session, home_id, user.id)
    person = None
    if person_id is not None:
        person = households._hold_person(session, person_id, scope.managed_people(session, user))
    elif households._used_here(session, home_id, name):
        raise Refused(f"Someone without a login in the household is called {name}. Pick them "
                      "from the list, or choose another name.")
    if session.query(User.id).filter(func.lower(User.username) == username.lower()).first():
        raise Refused("That username is taken.")
    word = households._sure_word(session, user, me)
    if authn.email_in_use(session, email):
        email = ""
    account = User(username=username, email=email or None, auth_source="local",
                   share_with_admins=False,                       # private (D-220)
                   # As one an admin types: a thief's, until somebody sure stands by it.
                   email_unproven_at=_now() if email and word != STEP else None)
    try:
        with session.begin_nested():
            session.add(account)
    except IntegrityError:                          # taken this very moment
        raise Refused("That username is taken.") from None
    session.add(HouseholdMember(user_id=account.id, household_id=home_id, role=MEMBER,
                                managed=True, managed_by=user.id, managed_with=word,
                                # Let in by them, for what the household shares (D-300).
                                managed_at=_now(), invited_by=user.id, joined_with=word))
    if person is None:
        traveller = TravelerIdentity(display_name=name, kind="guest", owner_id=account.id)
        session.add(traveller)
        session.flush()
        authn.link_traveller(session, account, traveller.id, only_unlinked=True)
    else:
        try:
            authn.link_traveller(session, account, person.id, only_unlinked=True,
                                 household_id=home_id)
        except (authn.NotLinkable, authn.TravellerTaken):
            session.rollback()
            raise NotFound from None
        households.login_given(session, user, person, account.id, askers)
    them = _member(session, account.id)
    code = _new_link(them, user.id, word)
    account_id = account.id
    _log(session, account_id, user.id, "household_account_created", f"household:{home_id}")
    session.commit()
    _tell_managers(session, home_id, "An account was created in your household, which its managers "
                   "look after.", by=user.id)
    households.tell_sharers(session, home_id, but=account_id)
    return account_id, code


# ------------------------------------------------------------------ the sign-in link
def _new_link(them: HouseholdMember, by: str, word: str | None) -> str:
    code = "yhl_" + secrets.token_urlsafe(32)
    now = _now()
    them.link_hash, them.link_by, them.link_with = households._hash(code), by, word
    them.link_at, them.link_expires_at = now, now + timedelta(hours=LINK_HOURS)
    return code


def _no_link(them: HouseholdMember) -> None:
    them.link_hash = them.link_by = them.link_with = them.link_at = them.link_expires_at = None


def drop_links(session: Session, *where) -> None:
    session.query(HouseholdMember).filter(HouseholdMember.link_hash.isnot(None), *where).update(
        {c: None for c in ("link_hash", "link_by", "link_with", "link_at", "link_expires_at")},
        synchronize_session="fetch")


def _end_resets(session: Session, user_id: str) -> None:
    """Reset links already sent: whoever had the account before may have asked for one."""
    session.query(PasswordResetToken).filter(
        PasswordResetToken.user_id == user_id, PasswordResetToken.used_at.is_(None)).update(
        {"used_at": _now()}, synchronize_session=False)


def no_link_for(session: Session, them: HouseholdMember, account: User) -> str:
    """Why this account can't have a sign-in link, wherever it is asked for, or ""."""
    if not takes_password(account):
        return ("Its password belongs to a sign-in provider, so there is no sign-in link. "
                "The provider can help.")
    if deletion.pending(account):
        return "The account is waiting to be deleted."
    if not account.is_active:
        return ("The account is turned off. Turn it on first." if them.turned_off
                else "The account is turned off by whoever looks after this server.")
    if _is(session, them, scope.making_in_doubt(session)):
        return _CONFIRM_FIRST
    return ""


def make_sign_in_link(session: Session, user, request, user_id: str) -> str:
    """A new one-time link, for a forgotten password. It ends the account's sessions at
    once and any earlier link. The password stands until the link is used."""
    if closed := closed_here(request):
        raise Refused(closed)
    them, account = _theirs(session, user, user_id)
    if problem := no_link_for(session, them, account):
        raise Refused(problem)
    _shows_its_them(session, user)
    word = households._sure_word(session, user, _member(session, user.id))
    if word != STEP and _is(session, them, scope.managed_in_doubt(session)):
        raise Refused(_CONFIRM_FIRST)
    if not _links.allow(user.id):
        raise Refused("That's enough sign-in links for today. Try again tomorrow.")
    code = _new_link(them, user.id, word)
    _end_resets(session, user_id)
    authn.end_sessions(session, account)
    _log(session, user_id, user.id, "household_sign_in_link")
    home_id = them.household_id
    session.commit()
    what = ("made a new sign-in link for {}. Whoever opens it chooses a new password and can sign "
            "in to that account. It was signed out everywhere.")
    _tell_account(session, user_id, "A manager of your household " + what.format("your account"),
                  always=True)
    _tell_managers(session, home_id, "A manager " + what.format("an account your household manages"),
                   by=user.id, always=True)
    return code


def _behind(session: Session, code: str) -> tuple[HouseholdMember, User] | None:
    """Whose link this is, if it works now: unused, not expired, for an account Run·dere
    signs in and that may be signed in to, made by someone who still manages it, and not
    in doubt."""
    M = HouseholdMember
    them = session.query(M).filter(
        M.link_hash == households._hash((code or "").strip()[:200]), M.managed.is_(True),
        M.link_expires_at > _now(), ~scope.link_in_doubt(session)).one_or_none()
    if them is None or session.query(M.user_id).join(User, User.id == M.user_id).filter(
            M.user_id == them.link_by, M.household_id == them.household_id,
            scope.acting_managers(session), scope.usable_account()).first() is None:
        return None
    account = session.get(User, them.user_id)
    if account is None or no_link_for(session, them, account):
        return None
    if them.link_with != STEP and _is(session, them, scope.managed_in_doubt(session)):
        return None
    return them, account


def link_opens(session: Session, request, code: str) -> User | None:
    """The account a link is for, to show who will sign in. Uses nothing up."""
    found = None if closed_here(request) else _behind(session, code)
    return found[1] if found else None


def use_link(session: Session, request, code: str, password: str, email: str) -> User:
    """Whoever holds the link chooses the password, and says which address resets go to:
    a manager, or whoever had the account before, may have set the one it has. Signs
    nobody in: the caller goes through `second_step_routes.sign_in`. Commits."""
    if closed := closed_here(request):
        raise Refused(closed)
    if not password:
        raise Refused("Choose a password.")
    email = (email or "").strip()
    found = _behind(session, code)
    if found is None:
        raise Refused(BAD_LINK)
    _hold_account(session, found[0].user_id)
    if not _lock(session, found[0].household_id) or (found := _behind(session, code)) is None:
        raise Refused(BAD_LINK)
    them, account = found
    if email and email != account.email:
        if (problem := authn.email_problem(email)) is not None:
            raise Refused(problem)
        if authn.email_in_use(session, email, exclude_id=account.id):
            raise Refused("That email is already used by another account.")
    sure, old = them.link_with == STEP, account.email
    them.entered_by, them.entered_with, them.entered_at = them.link_by, them.link_with, _now()
    _no_link(them)
    _end_resets(session, account.id)
    # What the form says, nothing included: an address left standing without a word could
    # be the one somebody else put there, and resets would go to them.
    account.email = email or None
    account.email_unproven_at = _now() if email and not sure else None
    if account.email != old:
        session.add(AccountEvent(user_id=account.id, actor_id=account.id, action="email_changed",
                                 detail=authn.mask_email(email)))
    authn.set_own_password(session, account, password, "household_password_set")
    if old and account.email != old:
        authn.tell_old_address(old, account)
    # Setting up a second step now needs no other link, as for an account just made, and
    # counts as proven, so only where a sure manager handed this one over (SPEC-17 §3.1).
    account.just_created = sure
    return account


# ------------------------------------------------------------------ looking after one
def _tell_account(session: Session, user_id: str, what: str, *, always: bool = False) -> None:
    """Not before anyone has signed in to it: until then the address is only what a
    manager typed, and may be anybody's."""
    account = session.get(User, user_id)
    if account is not None and account.last_login_at is not None:
        _tell(session, user_id, what, always=always, doubted_too=True)


def _done(session: Session, user, them: HouseholdMember, action: str, yours: str,
          theirs: str) -> None:
    user_id, home_id = them.user_id, them.household_id
    _log(session, user_id, user.id, action)
    session.commit()
    _tell_account(session, user_id, f"A manager of your household {yours}.")
    _tell_managers(session, home_id, f"A manager {theirs}.", by=user.id)


def turn_off(session: Session, user, user_id: str) -> None:
    them, account = _theirs(session, user, user_id)
    if not account.is_active:
        session.rollback()
        return
    account.is_active, them.turned_off = False, True
    drop_links(session, HouseholdMember.user_id == user_id)
    household_sharing.account_closed(session, user_id)      # turned on, it doesn't come back
    authn.end_sessions(session, account)
    _done(session, user, them, "household_account_off", "turned your account off",
          "turned an account your household manages off")


def turn_on(session: Session, user, user_id: str) -> None:
    """Only what a manager turned off. One an admin closed is the admins' to open."""
    them, account = _theirs(session, user, user_id)
    if account.is_active:
        session.rollback()
        return
    if not them.turned_off:
        raise Refused("Whoever looks after this server turned the account off, so only they can "
                      "turn it on.")
    account.is_active, them.turned_off = True, False
    _done(session, user, them, "household_account_on", "turned your account on again",
          "turned an account your household manages on again")


def sign_out(session: Session, user, user_id: str) -> None:
    them, account = _theirs(session, user, user_id)
    authn.end_sessions(session, account)
    _done(session, user, them, "household_signed_out", "signed your account out everywhere",
          "signed an account your household manages out everywhere")


def clear_step(session: Session, user, user_id: str) -> None:
    """A lost phone (SPEC-17 §4.1). It gives the manager no way in by itself: the
    password still stands. The caller has a fresh confirmation."""
    them, account = _theirs(session, user, user_id)
    _shows_its_them(session, user)
    home_id = them.household_id
    if not second_step.clear(session, account, actor=session.get(User, user.id), manager=True):
        raise Refused("That account has no second step.")
    _tell_managers(session, home_id, "A manager cleared the second step of an account your household "
                   "manages.", by=user.id, always=True)


def delete(session: Session, user, user_id: str, base_url: str = "") -> None:
    """Through D-242: locked now, deleted in 7 days, and a manager can cancel it. The
    caller has a fresh confirmation and the typed username."""
    if not deletion.available():
        raise NotFound
    deletion.lock_admins(session)                  # `request` takes them first
    them, account = _theirs(session, user, user_id)
    home_id = them.household_id
    drop_links(session, HouseholdMember.user_id == user_id)
    try:
        deletion.request(session, account, actor=session.get(User, user.id), by_manager=True,
                         base_url=base_url)
    except deletion.Refused as why:
        session.rollback()
        raise Refused(str(why)) from None
    _tell_managers(session, home_id, "A manager asked for an account your household manages to be "
                   f"deleted in {deletion.GRACE_DAYS} days. Any manager can cancel that.",
                   by=user.id, always=True)


def keep(session: Session, user, user_id: str, base_url: str = "") -> None:
    """Cancel a deletion a manager asked for. One the person or an admin asked for isn't
    a manager's to cancel."""
    deletion.lock_admins(session)
    them, account = _theirs(session, user, user_id)
    try:
        deletion.cancel(session, account, actor=session.get(User, user.id), by_manager=True,
                        base_url=base_url)
    except deletion.Refused as why:
        session.rollback()
        raise Refused(str(why)) from None


def release(session: Session, user, user_id: str) -> None:
    """It is an ordinary member from now on, for good. The caller has a fresh
    confirmation. One that waits is answered for or deleted instead."""
    them, account = _theirs(session, user, user_id)
    if _is(session, them, scope.managed_in_doubt(session)):
        raise Refused(_CONFIRM_FIRST)
    home_id = them.household_id
    let_go(session, them, user.id)
    session.commit()
    tell_released(session, [user_id])
    _tell_managers(session, home_id, "An account your household managed was released. It is an "
                   "ordinary member now, and only its owner looks after it.", by=user.id)


def let_go(session: Session, them: HouseholdMember, by: str | None, *,
           action: str = "household_released", settled: bool = False) -> None:
    """The one way an account stops being managed. What a manager turned off is on again,
    since no manager could do it any more. One in doubt is turned off instead, for an
    admin to look at: it must not get out by its household closing. `settled`: whoever
    runs the server says it is right."""
    account = session.get(User, them.user_id)
    if account is not None:
        if not settled and _is(session, them, scope.managed_in_doubt(session)):
            account.is_active = False
            them.shares_since = them.shares_with = None
            household_sharing.end(session, account.id)
            authn.end_sessions(session, account)
        elif them.turned_off:
            account.is_active = True
    them.managed = them.turned_off = False
    them.managed_by = them.managed_with = them.managed_at = None
    them.entered_by = them.entered_with = them.entered_at = None
    _no_link(them)
    _log(session, them.user_id, by, action)
    session.flush()


def tell_released(session: Session, ids: list[str]) -> None:
    for user_id in ids:
        _tell_account(session, user_id, "Your account isn't managed any more. Your household's "
                      "managers can't see your trips by managing it, or help you sign in.")


# ------------------------------------------------------------------ from outside the household
def managed(session: Session, user_id: str) -> HouseholdMember | None:
    them = _member(session, user_id)
    return them if them is not None and them.managed else None


def by_admin(session: Session, user_id: str, by: str | None, *, settled: bool = False) -> bool:
    """An admin releases an account, or it is given admin rights, which releases it: the
    one thing an admin has a say in here. The caller holds the account, and commits."""
    them = managed(session, user_id)
    if them is None or not _lock(session, them.household_id):
        return False
    them = managed(session, user_id)
    if them is None:
        return False
    let_go(session, them, by, action="released_from_household", settled=settled)
    return True


def admin_switched(session: Session, user_id: str) -> None:
    """An admin turned the account off or on: that is no manager's to undo."""
    session.query(HouseholdMember).filter(HouseholdMember.user_id == user_id).update(
        {"turned_off": False}, synchronize_session="fetch")


# ------------------------------------------------------------------ what only a password did
def hold_back(session: Session, made, entered, ids: set[str]) -> None:
    """These managers' accounts, and those entered with a link of theirs, wait until a
    sure manager says they are right; links that weren't used end. `made` and `entered`:
    since when. What a sure session did stays."""
    M = HouseholdMember
    for by, how, since in ((M.managed_by, M.managed_with, made),
                           (M.entered_by, M.entered_with, entered)):
        session.query(M).filter(M.managed.is_(True), by.in_(ids), how.is_(None), since).update(
            {how.key: PAUSED}, synchronize_session="fetch")
    session.query(M).filter(M.managed.is_(True), M.managed_with == PAUSED,
                            M.joined_with.is_(None)).update(
        {"joined_with": PAUSED}, synchronize_session="fetch")
    drop_links(session, M.link_by.in_(ids), func.coalesce(M.link_with, "") != STEP)


def homes_of(session: Session, ids: set[str]) -> set[str]:
    M = HouseholdMember
    return {h for (h,) in session.query(M.household_id).filter(
        M.managed.is_(True), or_(M.managed_by.in_(ids), M.entered_by.in_(ids), M.link_by.in_(ids)))}


def settle(session: Session, household_id: str) -> None:
    """Whoever runs the server says who manages the household, so its accounts are right."""
    M = HouseholdMember
    here = (M.household_id == household_id, M.managed.is_(True))
    session.query(M).filter(*here).update({"managed_with": STEP, "joined_with": STEP},
                                          synchronize_session="fetch")
    session.query(M).filter(*here, M.entered_at.isnot(None)).update(
        {"entered_with": STEP}, synchronize_session="fetch")


def drop_deletions(session: Session, ids: set[str] | None = None) -> None:
    """Deletions a manager asked for with only a password don't go on once a second step
    stands in between: nothing would bring the account back. `ids`: those managers', or
    None for every manager without a step proven by then, or who waits."""
    q = session.query(AccountDeletion).filter(
        AccountDeletion.status == deletion.PENDING, AccountDeletion.by_admin.is_(False),
        AccountDeletion.requested_by.isnot(None),
        AccountDeletion.requested_by != AccountDeletion.user_id)
    for rec in q.order_by(AccountDeletion.user_id).all():
        if ids is not None and rec.requested_by not in ids:
            continue
        if ids is None and _asked_surely(session, rec):
            continue
        if (account := deletion.lock_user(session, rec.user_id)) is not None:
            account.deletion_due_at = None
            _log(session, account.id, None, "household_deletion_off")
        rec.status, rec.finished_at = deletion.CANCELLED, _now()
    session.flush()


def _asked_surely(session: Session, rec: AccountDeletion) -> bool:
    from app.models import UserMfa
    step = session.query(UserMfa.confirmed_at).filter(
        UserMfa.user_id == rec.requested_by, UserMfa.proven.is_(True),
        UserMfa.confirmed_at.isnot(None)).scalar()
    return (step is not None and deletion._aware(step) <= deletion._aware(rec.requested_at)
            and session.query(HouseholdMember.user_id).filter(
                HouseholdMember.user_id == rec.requested_by,
                scope.acting_managers(session)).first() is not None)


def to_answer(session: Session, user) -> list[dict]:
    """The accounts that wait for this person to say they are right: a sure manager of the
    household, or whoever's name it was done in while they manage it."""
    me = scope.household_of(session, user)
    if me is None or not scope.is_household_manager(session, user):
        return []
    sure = _is(session, me, scope.sure_managers(session))
    M = HouseholdMember
    rows = session.query(M, User.username).join(User, User.id == M.user_id).filter(
        M.household_id == me.household_id, scope.managed_in_doubt(session)).order_by(User.username)
    out = []
    for them, username in rows:
        made = _is(session, them, scope.making_in_doubt(session))
        if sure or user.id == (them.managed_by if made else them.entered_by):
            out.append({"id": them.user_id, "username": username, "made": made,
                        "at": them.managed_at if made else them.entered_at,
                        "refused": REFUSED in (them.managed_with, them.entered_with)})
    return out


def _answering(session: Session, user, user_id: str) -> HouseholdMember:
    _hold_account(session, user.id)
    me = _member(session, user.id)
    if me is None or not _lock(session, me.household_id):
        raise NotFound
    if user_id not in {a["id"] for a in to_answer(session, user) if not a["refused"]}:
        raise NotFound
    return _member(session, user_id)


def stand_by(session: Session, user, user_id: str) -> None:
    """The account is right. The caller has checked that the session shows it's them
    (`second_step.proven_session`), and commits. Never surer than who says so."""
    them = _answering(session, user, user_id)
    me = _member(session, user.id)
    word = STEP if _is(session, me, scope.sure_managers(session)) else None
    if _is(session, them, scope.making_in_doubt(session)):
        them.managed_with = them.joined_with = word
    if them.entered_at is not None and them.entered_with != STEP:
        them.entered_with = word
    _log(session, user_id, user.id, "household_account_confirmed")


def take_back(session: Session, user, user_id: str) -> None:
    """It isn't. Nobody can sign in to it: one somebody else made is a manager's to
    delete, and one whose sign-in link somebody else used opens with a new link."""
    them = _answering(session, user, user_id)
    if _is(session, them, scope.making_in_doubt(session)):
        them.managed_with = REFUSED
    else:
        them.entered_with = REFUSED
    drop_links(session, HouseholdMember.user_id == user_id)
    _log(session, user_id, user.id, "household_account_refused")
    session.commit()


# ------------------------------------------------------------------ for the pages and the API
def listed(session: Session, user) -> list[dict]:
    """The managed accounts of this person's household, for its managers."""
    me = scope.household_of(session, user)
    if me is None or not scope.is_household_manager(session, user):
        return []
    M = HouseholdMember
    rows = (session.query(M, User, TravelerIdentity.display_name)
            .join(User, User.id == M.user_id)
            .outerjoin(TravelerIdentity, TravelerIdentity.id == User.traveler_id)
            .filter(M.household_id == me.household_id, M.managed.is_(True))
            .order_by(User.username).all())
    steps = _with_step(session, [u.id for _, u, _ in rows])
    out = []
    for them, u, name in rows:
        rec = deletion.record(session, u) if deletion.pending(u) else None
        out.append({
            "id": u.id, "username": u.username, "name": name, "sign_in": u.auth_source,
            "active": bool(u.is_active), "turned_off": bool(them.turned_off),
            "waits": _is(session, them, scope.managed_in_doubt(session)),
            "refused": them.managed_with == REFUSED,
            "second_step": u.id in steps, "entered": u.last_login_at is not None,
            "link_until": _until(them), "no_link": no_link_for(session, them, u),
            "deletion_due_at": u.deletion_due_at,
            "can_keep": rec is not None and deletion.asked_by_manager(rec)})
    return out


def _until(them: HouseholdMember) -> datetime | None:
    at = deletion._aware(them.link_expires_at)
    return at if them.link_hash is not None and at is not None and at > _now() else None


def _with_step(session: Session, ids: list[str]) -> set[str]:
    from app.models import UserMfa
    return {i for (i,) in session.query(UserMfa.user_id).filter(
        UserMfa.user_id.in_(ids), UserMfa.confirmed_at.isnot(None))}
