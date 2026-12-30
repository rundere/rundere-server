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
brought in do (SPEC-17 §3.2). That is written on the account (`AccountMark`), which keeps
it when it is released, when its household closes and wherever it goes next, and
`second_step.passes` asks about it for every credential (`scope.account_waits`). The one
in whose name it was done answers, wherever they are by then. Saying no closes the
account and gives them no power over it: only an admin or the operator opens it again
(`open_again`), unless a manager who is sure still manages it.

Every change holds the accounts, then the household (`_theirs`), and reads afresh. The
link's secret is shown once, kept only as a hash, and is never in a log line, an account
event or an address the server receives.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta

from sqlalchemy import and_, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import authn, household_sharing, households, scope, second_step
from app import account_deletion as deletion
from app.auth import RateLimiter
from app.config import settings
from app.households import (MEMBER, PAUSED, REFUSED, STEP, NotFound, Refused, _hold_account, _is,
                            _lock, _log, _member, _now, _tell, _tell_managers)
from app.models import (AccountDeletion, AccountEvent, AccountMark, HouseholdMember, MfaRecoveryCode,
                        PasswordResetToken, ServerSetting, TravelerIdentity, User, UserIntegration,
                        UserMfa)

MAX_ACCOUNTS = 10                 # in a household, and made in 30 days (`_room`)
LINK_HOURS = 24                   # as a setup link an admin hands over
MAX_USERNAME = 64                 # users.username
SETTING = "household_accounts"

_tries = RateLimiter(settings.login_rate_limit, settings.login_rate_window_seconds)
_DAY = 24 * 3600
_links = RateLimiter(10, _DAY)           # links a manager makes: each one is mailed
_links_for = RateLimiter(3, _DAY)        # …and for one account
_uses = RateLimiter(10, 900)             # tries at one link
_addresses = RateLimiter(3, _DAY)        # links that name one address
_deletions = RateLimiter(2, _DAY)        # requests for one account
_quiet = RateLimiter(5, _DAY)            # all other changes to one account that are mailed

_CONFIRM_FIRST = ("That account waits until a manager has said it's right. See Account, "
                  "Who can reach your trips.")
ADMIN = "admin"                   # `link_with` of a link that opens an account again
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


def _mark(session: Session, user_id: str) -> AccountMark | None:
    session.flush()
    return session.get(AccountMark, user_id, populate_existing=True)


def _in_doubt(session: Session, user_id: str, *whats: str) -> bool:
    session.flush()
    return session.query(AccountMark.user_id).filter(
        AccountMark.user_id == user_id, scope.mark_in_doubt(session, *whats)).first() is not None


def _whose(session: Session, user, me: HouseholdMember) -> dict:
    """Whose doing something is, as the four columns of a mark say it: this manager's, and
    when nobody is sure of that manager, who is `households.responsible` for them. That is
    written down now, because their place in the household can be gone by then."""
    return {"by": user.id, "under": _under(session, me), "with": households._sure_word(session, user, me),
            "at": _now()}


def _under(session: Session, me: HouseholdMember) -> str | None:
    who = households.responsible(session, me.user_id, me.household_id, own=True)
    return None if who == me.user_id else who or ""


def _write(mark: AccountMark, what: str, how: dict) -> None:
    for column, value in how.items():
        setattr(mark, f"{what}_{column}", value)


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
    accounts is."""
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
    how = _whose(session, user, me)
    account = User(username=username, auth_source="local",
                   share_with_admins=False)                       # private (D-220)
    try:
        with session.begin_nested():
            session.add(account)
    except IntegrityError:                          # taken this very moment
        raise Refused("That username is taken.") from None
    session.add(HouseholdMember(user_id=account.id, household_id=home_id, role=MEMBER,
                                # Let in by them, for what the household shares (D-300).
                                managed=True, invited_by=user.id, joined_with=how["with"]))
    # The address stays here, and not on the account, until the person takes it: nothing is
    # sent to what a manager typed, and nobody learns whether another account has it.
    mark = AccountMark(user_id=account.id, typed_email=email or None)
    _write(mark, "made", how)
    session.add(mark)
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
    code = _new_link(mark, user.id, how["with"])
    account_id = account.id
    _log(session, account_id, user.id, "household_account_created", f"household:{home_id}")
    session.commit()
    _tell_managers(session, home_id, "An account was created in your household, which its managers "
                   "look after.", by=user.id)
    return account_id, code


# ------------------------------------------------------------------ the sign-in link
def _new_link(mark: AccountMark, by: str | None, word: str | None) -> str:
    code = "yhl_" + secrets.token_urlsafe(32)
    now = _now()
    mark.link_hash, mark.link_by, mark.link_with = households._hash(code), by, word
    mark.link_at, mark.link_expires_at = now, now + timedelta(hours=LINK_HOURS)
    return code


def _no_link(mark: AccountMark) -> None:
    mark.link_hash = mark.link_by = mark.link_with = mark.link_at = mark.link_expires_at = None


def drop_links(session: Session, *where) -> None:
    session.query(AccountMark).filter(AccountMark.link_hash.isnot(None), *where).update(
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
    if _in_doubt(session, account.id, "made"):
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
    if word != STEP and _in_doubt(session, user_id):
        raise Refused(_CONFIRM_FIRST)
    if not (_links_for.allow(user_id) and _links.allow(user.id)):
        raise Refused("That's enough sign-in links for today. Try again tomorrow.")
    mark = _mark(session, user_id)
    if _in_doubt(session, user_id, "entered"):
        _shut(session, account, mark)       # as "Not us": what whoever had it connected goes
    code = _new_link(mark, user.id, word)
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


def _behind(session: Session, code: str) -> tuple[AccountMark, User] | None:
    """Whose link this is, if it works now: unused, not expired, for an account Run·dere
    signs in and that may be signed in to. A manager's: made by someone who still manages
    the account, and not in doubt. An admin's opens what waits, and nothing managed."""
    M, H = AccountMark, HouseholdMember
    mark = session.query(M).filter(
        M.link_hash == households._hash((code or "").strip()[:200]),
        M.link_expires_at > _now(), ~scope.link_in_doubt(session)).populate_existing().one_or_none()
    account = session.get(User, mark.user_id) if mark is not None else None
    if account is None:
        return None
    them = managed(session, account.id)
    if mark.link_with == ADMIN:
        usable = takes_password(account) and account.is_active and not deletion.pending(account)
        return (mark, account) if usable and them is None else None
    if them is None or no_link_for(session, them, account) or session.query(H.user_id).join(
            User, User.id == H.user_id).filter(
            H.user_id == mark.link_by, H.household_id == them.household_id,
            scope.acting_managers(session), scope.usable_account()).first() is None:
        return None
    if mark.link_with != STEP and _in_doubt(session, account.id):
        return None
    return mark, account


def link_opens(session: Session, request, code: str) -> User | None:
    """The account a link is for, to show who will sign in. Uses nothing up."""
    found = None if closed_here(request) else _behind(session, code)
    return found[1] if found else None


def typed_address(session: Session, account: User) -> str | None:
    """What a manager typed as their address, masked, for whoever opens the link."""
    mark = _mark(session, account.id)
    return authn.mask_email(mark.typed_email) if mark is not None else None


def keeps_address(account: User) -> bool:
    """May the address on the account stay as it is? Only one the person gave and signed
    in with, and not one that a password alone changed (SPEC-17 §3.1)."""
    return bool(account.email and account.last_login_at is not None
                and not second_step.email_doubted(account))


def use_link(session: Session, request, code: str, password: str, *, email: str = "",
             typed: bool = False, keep: bool = False) -> User:
    """Whoever holds the link chooses the password, and says which address resets go to:
    another one (`email`), the one the manager typed (`typed`), the one there is (`keep`),
    or none. Signs nobody in: the caller goes through `second_step_routes.sign_in`.
    Commits.

    An address another account has is left off, and the answer doesn't say so: the link's
    holder may be a manager finding out who is here. Under Account they see what is saved,
    so each link gives one try, and each address few."""
    if closed := closed_here(request):
        raise Refused(closed)
    if not _uses.allow(households._hash((code or "")[:200])):
        raise Refused("That's too many tries. Wait a while, then try again.")
    if not password:
        raise Refused("Choose a password.")
    email = (email or "").strip()
    if email and (problem := authn.email_problem(email)) is not None:
        raise Refused(problem)
    found = _behind(session, code)
    if found is None:
        raise Refused(BAD_LINK)
    _hold_account(session, found[0].user_id)
    if (them := managed(session, found[0].user_id)) is not None:
        _lock(session, them.household_id)
    if (found := _behind(session, code)) is None or not _take(session, found[0], code):
        raise Refused(BAD_LINK)
    mark, account = found
    how = {"by": mark.link_by, "under": None, "with": mark.link_with, "at": _now()}
    if mark.link_with == ADMIN:
        # Everything before this is behind them: the password, the step and the address went
        # when the link was made.
        for what in scope.MARKS:
            if _in_doubt(session, account.id, what):
                setattr(mark, f"{what}_with", STEP)
        mark.made_by = mark.made_under = None       # nor does it wait with whoever made it
        how["with"] = STEP
    elif them is not None and (maker := _member(session, mark.link_by)) is not None:
        how["under"] = _under(session, maker)
    _write(mark, "entered", how)
    sure, old = how["with"] == STEP, account.email
    wanted = email or (typed and mark.typed_email) or ""
    # Counted whether or not somebody has it, or waiting for it to be free would tell.
    free = _addresses.allow(wanted.lower()) if wanted else False
    if not authn.email_in_use(session, wanted, exclude_id=account.id) and free:
        account.email, account.email_unproven_at = wanted, None if sure else how["at"]
    elif not (keeps_address(account) and (keep or wanted)):
        # Said out loud on the page: one left standing without a word could be the one
        # somebody else put there, and resets would go to them.
        account.email = account.email_unproven_at = None
    mark.typed_email = None
    _no_link(mark)
    _end_resets(session, account.id)
    if account.email != old:
        session.add(AccountEvent(user_id=account.id, actor_id=account.id, action="email_changed",
                                 detail=authn.mask_email(account.email)))
    authn.set_own_password(session, account, password, "household_password_set", tell=old)
    if old and account.email != old:
        authn.tell_old_address(old, account)
    # Setting up a second step now needs no other link, as for an account just made, and
    # counts as proven, so only where a sure manager handed this one over (SPEC-17 §3.1).
    account.just_created = sure
    return account


def _take(session: Session, mark: AccountMark, code: str) -> bool:
    """Of two who use it at once, one gets it."""
    return session.query(AccountMark).filter(
        AccountMark.user_id == mark.user_id,
        AccountMark.link_hash == households._hash(code.strip()[:200])).update(
        {"link_expires_at": _now()}, synchronize_session=False) == 1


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
    if not _quiet.allow(user_id):                 # it is in the log all the same
        return
    _tell_account(session, user_id, f"A manager of your household {yours}.")
    _tell_managers(session, home_id, f"A manager {theirs}.", by=user.id)


def turn_off(session: Session, user, user_id: str) -> None:
    them, account = _theirs(session, user, user_id)
    if not account.is_active:
        session.rollback()
        return
    account.is_active, them.turned_off = False, True
    drop_links(session, AccountMark.user_id == user_id)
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
    if not deletion.pending(account) and not _deletions.allow(user_id):
        raise Refused("That was asked for twice today already. Try again tomorrow.")
    home_id = them.household_id
    drop_links(session, AccountMark.user_id == user_id)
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
    if _in_doubt(session, user_id):
        raise Refused(_CONFIRM_FIRST)
    home_id = them.household_id
    let_go(session, them, user.id, _whose(session, user, _member(session, user.id)))
    session.commit()
    tell_released(session, [user_id])
    _tell_managers(session, home_id, "An account your household managed was released. It is an "
                   "ordinary member now, and only its owner looks after it.", by=user.id)


def let_go(session: Session, them: HouseholdMember, by: str | None, how: dict | None = None, *,
           action: str = "household_released") -> None:
    """The one way an account stops being managed. Its marks stay, with who did this
    (`how`; None when an admin did, or nobody in particular), so one that waits goes on
    waiting. What a manager turned off is on again, since no manager could do it any more.
    Whoever came in with a manager's link signs in again."""
    account = session.get(User, them.user_id)
    if account is not None:
        if them.turned_off:
            account.is_active = True
        authn.end_sessions(session, account)
    them.managed = them.turned_off = False
    if (mark := _mark(session, them.user_id)) is not None:
        if how is not None:
            _write(mark, "released", how)
        mark.typed_email = None
        _no_link(mark)
    _log(session, them.user_id, by, action)
    session.flush()


def closing(session: Session, user) -> dict | None:
    """Whose doing it is that every account is released, before anybody's place goes."""
    me = _member(session, user.id)
    return _whose(session, user, me) if me is not None else None


def tell_released(session: Session, ids: list[str]) -> None:
    for user_id in ids:
        _tell_account(session, user_id, "Your account isn't managed any more, so sign in again. Your "
                      "household's managers can't see your trips by managing it, or help you sign "
                      "in.")


# ------------------------------------------------------------------ from outside the household
def managed(session: Session, user_id: str) -> HouseholdMember | None:
    them = _member(session, user_id)
    return them if them is not None and them.managed else None


def by_admin(session: Session, user_id: str, by: str | None) -> bool:
    """An admin releases an account, or it is given admin rights, which releases it: the
    one thing an admin has a say in here. The caller holds the account, and commits."""
    them = managed(session, user_id)
    if them is None or not _lock(session, them.household_id):
        return False
    them = managed(session, user_id)
    if them is None:
        return False
    let_go(session, them, by, action="released_from_household")
    return True


def open_again(session: Session, user_id: str, actor: User | None) -> str:
    """An admin, or the operator (None), opens an account that waits, whoever was asked or
    said no: a one-time link to choose a new password with, to hand to the person. What
    whoever had it before could come back with goes first: the password, the second step,
    the address, a provider's link, and everything connected. The caller holds the admins
    and has checked that it's the admin. It is released, so nobody else opens it. Commits."""
    _hold_account(session, user_id)
    by_admin(session, user_id, actor.id if actor else None)
    account, mark = session.get(User, user_id), _mark(session, user_id)
    if account is None or mark is None or not scope.account_waits(session, user_id):
        session.rollback()
        raise Refused("That account isn't waiting for anybody.")
    if deletion.pending(account) or not account.is_active:
        session.rollback()
        raise Refused("That account is turned off, or waiting to be deleted.")
    old = account.email
    _shut(session, account, mark)
    account.password_hash = account.password_chosen_by = None
    account.auth_source, account.external_subject, account.password_kept = "local", None, False
    account.email = account.email_unproven_at = None
    for model in (UserMfa, MfaRecoveryCode):
        session.query(model).filter(model.user_id == user_id).delete(synchronize_session=False)
    code = _new_link(mark, actor.id if actor else None, ADMIN)
    _log(session, user_id, actor.id if actor else None, "account_opened_again")
    session.commit()
    if old:
        authn.tell_old_address(old, account)
    return code


def _shut(session: Session, account: User, mark: AccountMark) -> None:
    """Nobody is in it any more, and nothing of theirs acts for it. What that removes, the
    person may have set up themself: Home tells them, until they have read it."""
    from app import integrations, oauth
    authn.end_sessions(session, account)
    _end_resets(session, account.id)
    gone = [integrations.LABELS[c.kind] for c in session.query(UserIntegration).filter(
        UserIntegration.user_id == account.id).order_by(UserIntegration.kind)]
    session.query(UserIntegration).filter(UserIntegration.user_id == account.id).delete(
        synchronize_session=False)
    apps, tokens = oauth.end_all(session, account)
    gone += [f"{n} {what}{'s' if n > 1 else ''}" for n, what in (
        (apps, "connected app"), (tokens, "API token")) if n]
    if gone:
        mark.removed = "; ".join([*filter(None, [mark.removed]), *gone])[:255]


def removed(session: Session, user) -> str | None:
    """What was removed from this person's account while it waited."""
    mark = session.get(AccountMark, user.id) if user is not None else None
    return mark.removed if mark is not None else None


def removed_read(session: Session, user) -> None:
    session.query(AccountMark).filter(AccountMark.user_id == user.id).update({"removed": None})
    session.commit()


def allow_sso(session: Session, admin: User, user_id: str) -> None:
    """An admin says that whoever signs in at the provider by this username is its person
    (`authn.named_by_a_manager`). Every session ends when they first do. Commits."""
    account, mark = session.get(User, user_id), _mark(session, user_id)
    if account is None or mark is None or account.external_subject or mark.sso_ok:
        raise Refused("That account can already be opened with single sign-on, or never needed it.")
    mark.sso_ok = True
    _log(session, user_id, admin.id, "sso_allowed")
    session.commit()


def admin_switched(session: Session, user_id: str) -> None:
    """An admin turned the account off or on: that is no manager's to undo."""
    session.query(HouseholdMember).filter(HouseholdMember.user_id == user_id).update(
        {"turned_off": False}, synchronize_session="fetch")


# ------------------------------------------------------------------ what only a password did
def hold_back(session: Session, since: datetime, ids: set[str]) -> None:
    """What these managers' passwords alone did to accounts since then waits, wherever the
    accounts are now, and links that weren't used end. What a sure session did stays, and
    what a manager did whom they made longer ago (SPEC-17 §3.2)."""
    M, H = AccountMark, HouseholdMember
    older = session.query(H.user_id).filter(H.role == households.MANAGER, H.manager_at < since)
    for what in scope.MARKS:
        by, under, how, at = (getattr(M, f"{what}_{c}") for c in ("by", "under", "with", "at"))
        session.query(M).filter(
            or_(by.in_(ids), and_(under.in_(ids), or_(by.is_(None), by.notin_(older)))),
            how.is_(None), at >= since).update(
            {how.key: PAUSED}, synchronize_session="fetch")
    session.query(H).filter(H.managed.is_(True), H.joined_with.is_(None), H.user_id.in_(
        session.query(M.user_id).filter(M.made_with == PAUSED))).update(
        {"joined_with": PAUSED}, synchronize_session="fetch")
    drop_links(session, M.link_by.in_(ids), func.coalesce(M.link_with, "").notin_((STEP, ADMIN)))


def homes_of(session: Session, ids: set[str]) -> set[str]:
    """Where the accounts are that these managers did something to, while managed."""
    M, H = AccountMark, HouseholdMember
    theirs = [getattr(M, f"{what}_{c}").in_(ids) for what in scope.MARKS for c in ("by", "under")]
    return {h for (h,) in session.query(H.household_id).join(M, M.user_id == H.user_id).filter(
        H.managed.is_(True), or_(M.link_by.in_(ids), *theirs))}


def hand_up(session: Session, user_id: str, to: str | None) -> None:
    """A manager nobody was sure of goes: whoever made them answers for those they made."""
    for what in scope.MARKS:
        under = getattr(AccountMark, f"{what}_under")
        session.query(AccountMark).filter(under == user_id).update(
            {under.key: to or ""}, synchronize_session="fetch")


def account_gone(session: Session, user_id: str) -> None:
    """An account is deleted: its own marks go. What it did to others stays marked, without
    it, and for what it answered for there is nobody left but an admin."""
    M = AccountMark
    own = _mark(session, user_id)
    if own is not None:
        # An account that was itself in question made others: they are as doubtful as it was.
        what = next((w for w in scope.MARKS if getattr(own, f"{w}_at") is not None
                     and getattr(own, f"{w}_with") != STEP), None)
        if what is not None:
            session.query(M).filter(M.made_by == user_id).update(
                {f"made_{c}": getattr(own, f"{what}_{c}") for c in ("by", "under", "with", "at")},
                synchronize_session="fetch")
    session.query(M).filter(M.user_id == user_id).delete(synchronize_session="fetch")
    for what in scope.MARKS:
        by, under = getattr(M, f"{what}_by"), getattr(M, f"{what}_under")
        session.query(M).filter(by == user_id).update({by.key: None}, synchronize_session="fetch")
        session.query(M).filter(under == user_id).update({under.key: ""}, synchronize_session="fetch")
    session.query(M).filter(M.link_by == user_id).update(
        {"link_by": None}, synchronize_session="fetch")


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


def _asked(mark: AccountMark, what: str) -> str | None:
    """In whose name it was done: whoever was responsible for the manager who did it, when
    nobody was sure of that one, or else that one."""
    under = getattr(mark, f"{what}_under")
    return getattr(mark, f"{what}_by") if under is None else under or None


def _open_questions(session: Session, user, user_id: str | None = None) -> dict[str, list[str]]:
    """{account: what of it waits for this person's word}. The one in whose name it was done
    is asked, whether or not they still manage it or are in the household. While it is
    managed, any manager of it who is sure can answer too."""
    M, H = AccountMark, HouseholdMember
    session.flush()
    me = scope.household_of(session, user) if scope.is_household_manager(session, user) else None
    here = {} if me is None else {i: me.household_id for (i,) in session.query(H.user_id).filter(
        H.household_id == me.household_id, H.managed.is_(True))}
    rows = session.query(M).filter(scope.mark_in_doubt(session), or_(M.user_id.in_(here), *(
        getattr(M, f"{what}_{c}") == user.id for what in scope.MARKS for c in ("by", "under"))))
    if user_id is not None:
        rows = rows.filter(M.user_id == user_id)
    out: dict[str, list[str]] = {}
    for mark in rows.all():
        for what in scope.MARKS:
            if (getattr(mark, f"{what}_with") != REFUSED and _in_doubt(session, mark.user_id, what)
                    and households.may_answer(session, user, _asked(mark, what),
                                              here.get(mark.user_id),
                                              own=getattr(mark, f"{what}_under") is None)):
                out.setdefault(mark.user_id, []).append(what)
    return out


def to_answer(session: Session, user) -> list[dict]:
    """The accounts that wait for this person to say they are right."""
    asked = _open_questions(session, user)
    names = dict(session.query(User.id, User.username).filter(User.id.in_(asked)).all())
    out = []
    for user_id in sorted(set(asked) & set(names), key=lambda i: names[i]):
        whats, mark = asked[user_id], _mark(session, user_id)
        out.append({"id": user_id, "username": names[user_id], "whats": whats,
                    "managed": managed(session, user_id) is not None,
                    "at": max(getattr(mark, f"{w}_at") for w in whats)})
    return out


def _answering(session: Session, user, user_id: str) -> tuple[AccountMark, list[str]]:
    _hold(session, user, user_id)
    if (them := managed(session, user_id)) is not None:
        _lock(session, them.household_id)
    whats = _open_questions(session, user, user_id).get(user_id)
    if not whats:
        raise NotFound
    return _mark(session, user_id), whats


def stand_by(session: Session, user, user_id: str) -> None:
    """The account is right. The caller has checked that the session shows it's them
    (`second_step.proven_session`), and commits. That covers the address given with the
    link, unless it was changed since."""
    mark, whats = _answering(session, user, user_id)
    account, them = session.get(User, user_id), managed(session, user_id)
    if "entered" in whats and account.email_unproven_at == mark.entered_at:
        account.email_unproven_at = None
    for what in whats:
        setattr(mark, f"{what}_with", STEP)
    if them is not None and "made" in whats:
        them.joined_with = STEP
    _log(session, user_id, user.id, "household_account_confirmed")


def take_back(session: Session, user, user_id: str) -> None:
    """It isn't. Nobody is in the account from now on, and nothing connected to it acts. It
    gives whoever says so no power over it (SPEC-17 §3.2): while it is managed, a sure
    manager can make its person a new link, or delete one somebody else made; otherwise
    only an admin or the operator opens it (`open_again`)."""
    mark, whats = _answering(session, user, user_id)
    for what in whats:
        setattr(mark, f"{what}_with", REFUSED)
    _no_link(mark)
    _shut(session, session.get(User, user_id), mark)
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
        mark = _mark(session, u.id)
        rec = deletion.record(session, u) if deletion.pending(u) else None
        out.append({
            "id": u.id, "username": u.username, "name": name, "sign_in": u.auth_source,
            "active": bool(u.is_active), "turned_off": bool(them.turned_off),
            "waits": scope.account_waits(session, u.id),
            "refused": mark.made_with == REFUSED,
            "second_step": u.id in steps, "entered": u.last_login_at is not None,
            "link_until": _until(mark), "no_link": no_link_for(session, them, u),
            "deletion_due_at": u.deletion_due_at,
            "can_keep": rec is not None and deletion.asked_by_manager(rec)})
    return out


def _until(mark: AccountMark) -> datetime | None:
    at = deletion._aware(mark.link_expires_at)
    return at if mark.link_hash is not None and at is not None and at > _now() else None


def _with_step(session: Session, ids: list[str]) -> set[str]:
    from app.models import UserMfa
    return {i for (i,) in session.query(UserMfa.user_id).filter(
        UserMfa.user_id.in_(ids), UserMfa.confirmed_at.isnot(None))}
