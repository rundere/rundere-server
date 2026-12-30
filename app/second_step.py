"""Run·dere — a second step at sign-in (SPEC-17, D-287).

An admin can require one from everyone, and anyone can turn one on for
themselves. It is a code from an authenticator app (RFC 6238), with recovery
codes for a lost phone. This module is the service; the pages are
app/second_step_routes.py.

**The one check is `passes`.** Every credential that reaches a page, the API or
MCP is resolved by `authn.user_from_token`, `authn.resolve_proxy_user` or
`oauth.pat_user`, and each of them asks it. The fact it reads ("this began with
a second step") is in the signed web or app token (`mfa`), or on the stored
refresh token, code, grant or personal token. It is copied when one is
exchanged for another and never upgraded, and leaving it out means no.

**Half signed in** (the password was right, the code is still to come) is a
cookie of its own kind (`typ="second_step"`). It opens nothing: no resolver
takes that kind, and only the /second-step pages read it.

Nothing here logs, stores in the clear or puts in an account event a key, a
code or a link.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
import secrets
import struct
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode

from sqlalchemy import case, func, or_, update

from app import secretbox
from app.auth import Backoff, RateLimiter, client_ip
from app.config import settings
from app.models import (AccountEvent, MfaRecoveryCode, OAuthGrant, PersonalApiToken,
                        RefreshToken, ServerSetting, User, UserMfa)

log = logging.getLogger("rundere.second_step")

RECOVERY_CODES = 10
LINK_EMAILED = 3600                # seconds an emailed setup link works
LINK_HANDED = 24 * 3600            # …and one an admin hands over in person
EMAIL_DOUBT = 90 * 86400           # how long an address set with only a password is doubted


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _epoch(at) -> float | None:
    if at is None or isinstance(at, (int, float)):
        return at
    return (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).timestamp()


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


# --------------------------------------------------------------------------- is one required
_REQUIRED, _SINCE = "second_step_required", "second_step_since"
_ENV, _NOTICE = "second_step_env", "second_step_notice"


class Misconfigured(RuntimeError):
    """TX_MFA_REQUIRED is on and nobody could set a second step up."""


def _values(session) -> dict[str, str]:
    return {r.key: r.value for r in session.query(ServerSetting).filter(
        ServerSetting.key.in_((_REQUIRED, _SINCE, _ENV, _NOTICE))).all()}


def _put(session, key: str, value: str, actor: User | None = None) -> None:
    row = session.get(ServerSetting, key) or ServerSetting(key=key)
    row.value, row.updated_at = value, _now()
    row.updated_by = actor.id if actor is not None else None
    session.add(row)
    session.flush()


def _off() -> bool:
    from app import demo
    return demo.enabled()          # D-198: a demo holds nothing real and changes nothing


def required(session) -> bool:
    """Does everyone on this server need a second step?"""
    return not _off() and (settings.mfa_required or _values(session).get(_REQUIRED) == "1")


# What a password alone did longer ago than this before a second step came to stand
# isn't in doubt (§3.2): the person was mailed when it happened, and someone who
# left a household long ago mustn't get a say in it.
IN_DOUBT = timedelta(days=30)


def doubt_from(session) -> datetime | None:
    """Since when what was done with only a password waits, because the server
    requires a second step. None: it doesn't. A person's own step marks what is
    theirs when it is proven (`access_review.step_proven`)."""
    if not required(session):
        return None
    since = int(_values(session).get(_SINCE) or 0)
    return (datetime.fromtimestamp(since, timezone.utc) if since else _now()) - IN_DOUBT


def enrolled(session, user) -> bool:
    """Has this person their own second step, set up and working?"""
    return session.query(UserMfa.id).filter(
        UserMfa.user_id == user.id, UserMfa.confirmed_at.isnot(None)).first() is not None


def passes(session, user: User, passed: bool, *, began=None, waived: bool = False) -> bool:
    """May this credential be used? `passed`: it began with a second step.
    `began`: when it was made. A credential without one that is older than the
    moment a second step was last required stays ended, even after the
    requirement is lifted. `waived`: a personal token an admin chose to keep."""
    user.passed_second_step = bool(passed)
    if _off():
        return True
    from app import scope
    user.managed_account, waits = scope.looked_after(session, user)
    if waits:                                # only a manager's password made it (D-299)
        return False
    needed = required(session)
    # A step that a password alone may have set up counts for nothing here,
    # whatever was made with it, until an admin says it's them (§3.1).
    if needed and doubt(session, user) == STEP_DOUBT:
        return False
    if passed:
        return True
    if waived:
        return not (needed and doubt(session, user))
    values = _values(session)
    if settings.mfa_required or values.get(_REQUIRED) == "1":
        return False
    since = int(values.get(_SINCE) or 0)
    if began is not None and since and int(_epoch(began)) <= since:
        return False
    return not enrolled(session, user)


# --------------------------------------------------------------------------- is it really them (§3.1)
# Until a second step is required, a password alone can change the address its
# setup link goes to, or set one up first. So both remember how they came about.
STEP_DOUBT, EMAIL_DOUBTED, PASSWORD_DOUBT = "step", "email", "password"


def email_doubted(user) -> bool:
    at = _epoch(user.email_unproven_at)
    return at is not None and time.time() - at < EMAIL_DOUBT


def proven_session(session, user, passed: bool) -> bool:
    """Does this session show more than the password? Not by passing a second
    step that itself was never proven, or a thief's own one would vouch for them."""
    if not passed:
        return False
    row = _row(session, user)
    return row is None or row.confirmed_at is None or bool(row.proven)


def doubt(session, user) -> str:
    """Why this account needs an admin's word where a second step is required:
    its step, or the address its setup link would go to. "" when it doesn't."""
    row = session.query(UserMfa.proven).filter(
        UserMfa.user_id == user.id, UserMfa.confirmed_at.isnot(None)).first()
    if row is not None:
        return "" if row.proven else STEP_DOUBT
    return EMAIL_DOUBTED if link_reaches(user) and email_doubted(user) else ""


def has_proven(session, user) -> bool:
    """A second step of their own that shows it's them."""
    return session.query(UserMfa.id).filter(
        UserMfa.user_id == user.id, UserMfa.confirmed_at.isnot(None),
        UserMfa.proven.is_(True)).first() is not None


def held(session, user) -> str:
    return doubt(session, user) if required(session) else ""


def admin_may_know_password(user) -> bool:
    """An admin chose this password, or may have (D-211, §4.2). An account
    nobody has signed in to holds nothing yet; behind a proxy that isn't
    recorded, so there it doesn't count."""
    if not user.password_chosen_by or user.auth_source != "local":
        return False
    return user.last_login_at is not None or settings.auth_proxy_header_trust


def waiting(session) -> list[dict]:
    """The accounts that need an admin, now or once a second step is required:
    {user, email, why}."""
    out = []
    for user in session.query(User).filter(User.is_active.is_(True)).order_by(User.username):
        why = doubt(session, user)
        if not why and not enrolled(session, user) and not link_reaches(user) \
                and admin_may_know_password(user):
            why = PASSWORD_DOUBT              # nobody but the operator could hand them a link
        if why:
            out.append({"user": user, "why": why})
    return out


def lock(session, user) -> None:
    """Take the account's row before looking at it and changing it, so nothing
    changes in between. An UPDATE, not only FOR UPDATE, so SQLite waits too.
    Always this row before the person's `user_mfa`, so two can't deadlock."""
    session.execute(update(User).where(User.id == user.id).values(
        token_version=User.token_version).execution_options(synchronize_session=False))
    session.refresh(user)


def seen(session, user) -> str:
    """A digest of what an admin is shown about an account, for the forms on that
    page to carry: they act on that and on nothing that changed since (§3.1)."""
    from app import authn
    row = _row(session, user)
    return authn.digest("seen", [
        user.id, user.email, _epoch(user.email_unproven_at), _enrolment(session, user),
        bool(row is not None and row.proven), user.token_version, user.password_hash,
        user.password_chosen_by, user.auth_source, user.last_login_at is None, user.is_active])


def not_proven(session, admin: User, *, need_step: bool) -> str:
    """Why this admin's session can't do what decides who gets in, or "". It
    takes a second step that shows it's them, or a thief with only an admin's
    password could vouch for themselves (§3.1). `need_step`: also from an admin
    who has none, for what makes another account's step count."""
    if _off() or proven_session(session, admin, admin.passed_second_step):
        return ""
    if not enrolled(session, admin):
        return "Set up your own second step first, under Account." if need_step else ""
    if doubt(session, admin) != STEP_DOUBT:
        return "Sign in again with your second step first."
    if link_reaches(admin) and not email_doubted(admin):
        return ("Your own second step was set up with only a password. Remove it under Account and "
                "set it up again with the link we email you, or have another admin confirm it.")
    return ("Your own second step was set up with only a password. Have another admin confirm it, or "
            "whoever runs the server: python -m app.cli mfa-confirm " + admin.username)


RECENT = timedelta(days=30)


def recent(session, admin: User) -> list[dict]:
    """Every other admin, and accounts made lately, to look through before a second
    step is required: someone with an admin's password could have made one."""
    since = _now() - RECENT
    events = session.query(AccountEvent).filter(
        AccountEvent.action.in_(("account_created", "household_account_created", "admin_on"))).order_by(AccountEvent.at).all()
    by = {(e.user_id, e.action): e for e in events}
    names = dict(session.query(User.id, User.username).all())
    out = []
    for user in session.query(User).filter(
            User.id != admin.id, or_(User.created_at >= since, User.is_admin.is_(True))
            ).order_by(User.is_admin.desc(), User.created_at):
        made, named = by.get((user.id, "account_created")), by.get((user.id, "admin_on"))
        # Never which manager: who is in a household isn't an admin's to know (SPEC-16 §5).
        by_household = (user.id, "household_account_created") in by
        out.append({"user": user, "by": "a household manager" if by_household
                    else names.get(made.actor_id) if made else None,
                    "admin_at": named.at if named and user.is_admin else None,
                    "admin_by": names.get(named.actor_id) if named else None})
    return out


def seen_recent(session, admin: User) -> str:
    from app import authn
    return authn.digest("recent", [[r["user"].id, r["user"].email, r["user"].is_admin]
                                   for r in recent(session, admin)])


def vouch(session, user, *, actor: User | None) -> bool:
    """An admin (or the operator) says the address and the step are this
    person's. The caller has checked the admin can't sign in as them."""
    lock(session, user)
    if not doubt(session, user):
        session.rollback()
        return False
    _trust(session, user)
    audit(session, user, "mfa_confirmed", actor)
    session.commit()
    _mail(user, "Your Run·dere sign-in was confirmed",
          "Someone who looks after this server confirmed that this email address, and any "
          "second step you have set up, are yours.")
    return True


def _trust(session, user) -> None:
    user.email_unproven_at = None
    session.query(UserMfa).filter_by(user_id=user.id).update(
        {UserMfa.proven: UserMfa.confirmed_at.isnot(None)}, synchronize_session=False)
    from app import access_review
    access_review.step_proven(session, user)


def notice_due(session) -> bool:
    """Should admins still be told that a second step can be required (§3)?"""
    if _off() or settings.mfa_required:
        return False
    values = _values(session)
    return values.get(_REQUIRED) != "1" and values.get(_NOTICE) != "dismissed"


def notice_for(user) -> bool:
    """`notice_due` for the page header, which has no database session. Admins only."""
    if user is None or not getattr(user, "is_admin", False):
        return False
    try:
        from app.db import SessionLocal
        with SessionLocal() as session:
            return notice_due(session)
    except Exception:  # noqa: BLE001 - the page must render without it
        return False


def dismiss_notice(session, admin: User | None) -> None:
    _put(session, _NOTICE, "dismissed", admin)
    session.commit()


# Credentials that began without a second step and still work.
def _open(model, *extra):
    return (model.mfa.is_(False), model.revoked_at.is_(None), *extra)


def affected(session) -> dict[str, int]:
    """What requiring one would end, for the page: people without a second step
    of their own, app sign-ins and connected apps, and personal tokens."""
    now = _now()
    return {
        "people": session.query(User).filter(
            User.is_active.is_(True), ~User.id.in_(
                session.query(UserMfa.user_id).filter(UserMfa.confirmed_at.isnot(None)))).count(),
        "apps": sum(session.query(m).filter(*_open(m, m.expires_at > now)).count()
                    for m in (RefreshToken, OAuthGrant)),
        "tokens": session.query(PersonalApiToken).filter(
            *_open(PersonalApiToken, or_(PersonalApiToken.expires_at.is_(None),
                                         PersonalApiToken.expires_at > now))).count(),
        "token_owners": [(name, n) for name, n in session.query(
            User.username, func.count(PersonalApiToken.id)).join(
                PersonalApiToken, PersonalApiToken.user_id == User.id).filter(
                *_open(PersonalApiToken, or_(PersonalApiToken.expires_at.is_(None),
                                             PersonalApiToken.expires_at > now))
                ).group_by(User.username).order_by(User.username)],
        "kept": session.query(PersonalApiToken).filter(
            *_open(PersonalApiToken, PersonalApiToken.mfa_waived.is_(True))).count(),
    }


def _end_open(session, *, keep_tokens: bool) -> None:
    """End every credential that began without a second step. Web and app
    sessions are signed tokens with no row, so the moment is recorded and
    `passes` refuses the older ones."""
    _put(session, _SINCE, str(int(time.time())))
    for model in (RefreshToken, OAuthGrant):
        session.query(model).filter(*_open(model)).update(
            {model.revoked_at: _now()}, synchronize_session=False)
    if not keep_tokens:
        revoke_open_tokens(session)


def revoke_open_tokens(session) -> int:
    return session.query(PersonalApiToken).filter(*_open(PersonalApiToken)).update(
        {PersonalApiToken.revoked_at: _now()}, synchronize_session=False)


def _households_too(session) -> None:
    """Logins approved with only a password wait from now on (§3.2), and deletions a
    manager asked for with one end."""
    from app import households, managed_accounts, scope
    session.flush()
    managed_accounts.drop_deletions(session)
    households.shut(session, scope.in_doubt(session))


def turn_on(session, admin: User, *, keep_tokens: bool = False) -> None:
    """Require a second step from everyone (§3). The caller has checked that
    `admin`'s own session passed a proven one, so they aren't locked out."""
    if required(session):
        return
    if keep_tokens:
        session.query(PersonalApiToken).filter(*_open(PersonalApiToken)).update(
            {PersonalApiToken.mfa_waived: True}, synchronize_session=False)
    _end_open(session, keep_tokens=keep_tokens)
    _put(session, _REQUIRED, "1", admin)
    _households_too(session)
    audit(session, admin, "mfa_required_on", admin, "API tokens kept" if keep_tokens else "")
    session.commit()
    _tell_admins(session, f"{admin.username} turned on “Require a second step”. "
                          "Everyone now needs one to sign in.")


def turn_off(session, admin: User) -> None:
    _put(session, _REQUIRED, "0", admin)
    audit(session, admin, "mfa_required_off", admin)
    session.commit()
    _tell_admins(session, f"{admin.username} turned off “Require a second step”. "
                          "A password alone signs people in again, unless they have "
                          "their own second step.")


def admin_made(session, user: User, by: User | None) -> None:
    """Tell every other admin (§3). A new admin can let people in, so one made with a
    stolen password mustn't go unnoticed. `by` None: the server or its provider."""
    _tell_admins(session, f"{user.username} was made an admin by "
                          f"{by.username if by else 'whoever runs the server or its sign-in'}.",
                 but=user)


def _tell_admins(session, text: str, but: User | None = None) -> None:
    from app import notify
    from app.email import send_email
    try:
        notify.dispatch("accounts", "Sign-in security changed", text)
    except Exception:                                  # never fail the change itself
        log.warning("sign-in security: admin notification failed")
    for admin in session.query(User).filter(User.is_admin.is_(True), User.is_active.is_(True),
                                            User.email.isnot(None),
                                            User.id != (but.id if but else "")).all():
        send_email(admin.email, "Run·dere: sign-in security changed",
                   f"{text}\n\nIf you didn't expect this, check Users › Sign-in security.")


def startup(session) -> None:
    """TX_MFA_REQUIRED changes outside the app, so notice it here: turning it on
    ends the same sessions as the button, and either change is logged and told."""
    from sqlalchemy.exc import IntegrityError
    try:
        _startup(session)
    except IntegrityError:                 # another worker starting now noticed it too
        session.rollback()
        _startup(session)


def _startup(session) -> None:
    if _off():
        return
    if settings.mfa_required and not secretbox.available():
        # Falling back to passwords would hide the problem, and running would
        # lock everyone out.
        raise Misconfigured("TX_MFA_REQUIRED needs an encryption key for the codes' secrets "
                            f"(D-151): {secretbox.problem()}")
    values = _values(session)
    if values.get(_REQUIRED) == "1" and not secretbox.available():
        log.error("a second step is required, but its secrets can't be read: %s Only recovery "
                  "codes work until the key is back.", secretbox.problem())
    was = values.get(_ENV) == "1"
    if settings.mfa_required == was:
        return
    if settings.mfa_required:
        session.query(PersonalApiToken).filter(*_open(
            PersonalApiToken, PersonalApiToken.mfa_waived.is_(False))).update(
            {PersonalApiToken.revoked_at: _now()}, synchronize_session=False)
        if values.get(_REQUIRED) != "1":               # or it would move `doubt_from` on
            _end_open(session, keep_tokens=True)       # the waived ones: an admin's choice
    _put(session, _ENV, "1" if settings.mfa_required else "0")
    if settings.mfa_required:
        _households_too(session)
    state = "on" if settings.mfa_required else "off"
    session.add(AccountEvent(user_id=None, actor_id=None, action=f"mfa_required_{state}",
                             detail="TX_MFA_REQUIRED"))
    session.commit()
    log.warning("TX_MFA_REQUIRED is now %s", state)
    if settings.mfa_required and (n := len(waiting(session))):
        log.warning("%d account(s) need an admin before they can sign in: see Users › Sign-in "
                    "security, or `python -m app.cli mfa-confirm <username>`", n)
    _tell_admins(session, f"TX_MFA_REQUIRED was turned {state} by whoever runs the server.")


# --------------------------------------------------------------------------- codes (RFC 6238)
STEP = 30


def totp(key: bytes, step: int, digits: int = 6) -> str:
    mac = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    at = mac[-1] & 0x0F
    return str((struct.unpack(">I", mac[at:at + 4])[0] & 0x7FFFFFFF) % 10 ** digits).zfill(digits)


def _clean(code: str) -> str:
    return re.sub(r"[\s-]", "", (code or "")[:64]).upper()


def _match(key: str, code: str, now: float | None = None) -> int | None:
    """The time step `code` belongs to, or None: this one, or one either side
    for a phone whose clock is a little off."""
    if not re.fullmatch(r"[0-9]{6}", code):
        return None
    raw, current, found = base64.b32decode(key), int((now or time.time()) // STEP), None
    for step in (current - 1, current, current + 1):
        if hmac.compare_digest(totp(raw, step), code):
            found = step
    return found


def _aad(row: UserMfa) -> bytes:
    return secretbox.aad_for(row.id, row.user_id, "mfa")


def _row(session, user) -> UserMfa | None:
    return session.query(UserMfa).filter_by(user_id=user.id).populate_existing().one_or_none()


def _row_or_new(session, user) -> UserMfa:
    from sqlalchemy.exc import IntegrityError
    row = _row(session, user)
    if row is None:
        try:
            with session.begin_nested():               # keeps the caller's lock on the account
                session.add(UserMfa(user_id=user.id))
        except IntegrityError:                         # made by a parallel request
            pass
        row = _row(session, user)
    return row


def _recovery_hash(user_id: str, code: str) -> str:
    return _hash(f"{user_id}:{code}")


def _new_recovery_codes(session, user) -> list[str]:
    """Ten new ones; the old ones stop working. 80 random bits each, so a hash
    from a leaked database can't be worked backwards."""
    session.query(MfaRecoveryCode).filter_by(user_id=user.id).delete(synchronize_session=False)
    out = []
    for _ in range(RECOVERY_CODES):
        code = base64.b32encode(secrets.token_bytes(10)).decode()
        session.add(MfaRecoveryCode(user_id=user.id, code_hash=_recovery_hash(user.id, code)))
        out.append("-".join(code[i:i + 4] for i in range(0, 16, 4)).lower())
    return out


def recovery_left(session, user) -> int:
    return session.query(MfaRecoveryCode).filter_by(user_id=user.id, used_at=None).count()


def verify(session, user, code: str) -> bool:
    """Spend a code from the app, or a recovery code. Each works once: the
    conditional UPDATE is what decides, so of two requests with the same code
    at the same moment only one gets in (Postgres re-checks the WHERE after the
    row lock; SQLite has one writer). Commits."""
    code = _clean(code)
    row = _row(session, user)
    if row is None or row.confirmed_at is None:
        return False
    if is_recovery_code(code):
        used = session.execute(update(MfaRecoveryCode).where(
            MfaRecoveryCode.user_id == user.id, MfaRecoveryCode.used_at.is_(None),
            MfaRecoveryCode.code_hash == _recovery_hash(user.id, code)).values(
                used_at=_now()).execution_options(synchronize_session=False)).rowcount == 1
        if used:
            audit(session, user, "mfa_recovery_used", user)
        session.commit()
        if used:
            left = recovery_left(session, user)
            _mail(user, "A recovery code was used on your Run·dere account",
                  f"Someone used a recovery code to confirm it was you. {left} of them are left.")
        return used
    try:
        step = _match(secretbox.decrypt(row.secret_enc or "", _aad(row)), code)
    except secretbox.SecretError as err:
        log.error("a second step can't be checked: %s", err)
        return False
    if step is None:
        return False
    spent = session.execute(update(UserMfa).where(
        UserMfa.id == row.id, UserMfa.secret_enc == row.secret_enc,
        or_(UserMfa.last_step.is_(None), UserMfa.last_step < step)).values(
            last_step=step).execution_options(synchronize_session=False)).rowcount == 1
    session.commit()
    return spent


# Wrong codes, apart from wrong passwords: nobody reaches a code without the
# password, so a stranger can't use up someone's tries (§4).
#
# - Each browser or address waits after ten, longer each time.
# - An address can be changed at will, so all the browsers we don't know share a
#   ceiling as well, and so do all the ones we know, apart: a guesser can't use up
#   the tries of a browser its owner has used.
# - Those are in memory. What bounds a guesser for good is the month's allowance,
#   in the database: `_BUDGET`. Any 30 days touch two windows, 2 x (60 + 40) tries,
#   and two emailed resets, 2 x 60 more (`give_back`): 320. A code is one of a
#   million and three are good at a time, so that hits less than once in 1,000.
# - A recovery code gets past all of it: at 80 random bits it can't be guessed.
_counting = threading.Lock()
_codes = Backoff(settings.login_rate_limit)
_ceilings = {False: Backoff(settings.login_rate_limit * 2),        # by "is it known?"
             True: Backoff(settings.login_rate_limit * 2)}
_BUDGET = {False: 60, True: 40}
_BUDGET_DAYS = 30
_passwords = RateLimiter(settings.login_rate_limit, settings.login_rate_window_seconds)
TOO_MANY = "Too many attempts. Wait a while and try again, or use a recovery code."
KNOWN_COOKIE, _KNOWN_TYP, _KNOWN_TTL = "rundere_known_browser", "known_browser", 365 * 86400


def is_recovery_code(code: str) -> bool:
    return re.fullmatch(r"[A-Z2-7]{16}", _clean(code)) is not None


def _enrolment(session, user) -> str:
    row = _row(session, user)
    if row is None or row.confirmed_at is None:
        return ""
    return row.enrolment_id or str(_epoch(row.confirmed_at))


def known_browser(request, session, user) -> str | None:
    """This browser gave a right code from the app, for the second step the
    person has now and since their password last changed."""
    from app import authn
    claims = authn.jwt_decode(request.cookies.get(KNOWN_COOKIE, "") or "")
    if (not claims or claims.get("typ") != _KNOWN_TYP or claims.get("sub") != user.id
            or claims.get("ver") != user.token_version
            or claims.get("enr") != (_enrolment(session, user) or None)):
        return None
    return str(claims.get("id"))


def remember_browser(request, response, session, user, known: str | None = None) -> None:
    """Only after a code from the app: ten recovery codes would make ten
    browsers. It opens nothing; it keeps other people's wrong codes from
    counting against this one. `known`: keep that id."""
    from app import authn
    now = int(time.time())
    token = authn.jwt_encode({
        "typ": _KNOWN_TYP, "sub": user.id, "ver": user.token_version,
        "enr": _enrolment(session, user), "iat": now, "exp": now + _KNOWN_TTL,
        "id": known or known_browser(request, session, user) or secrets.token_hex(8)})
    response.set_cookie(KNOWN_COOKIE, token, max_age=_KNOWN_TTL, httponly=True,
                        secure=settings.auth_cookie_secure, samesite="lax", path="/")


def _allowance(known: bool):
    return (UserMfa.known_wrong, UserMfa.known_since) if known else \
        (UserMfa.wrong, UserMfa.wrong_since)


def _spend(session, user, known: bool) -> bool:
    """Take one try from the month's allowance; one statement, so parallel
    guesses and other workers can't get more than there are."""
    count, since = _allowance(known)
    old = or_(since.is_(None), since < _now() - timedelta(days=_BUDGET_DAYS))
    ok = session.execute(update(UserMfa).where(
        UserMfa.user_id == user.id, or_(old, count < _BUDGET[known])).values(
            {count: case((old, 1), else_=count + 1), since: case((old, _now()), else_=since)}
            ).execution_options(synchronize_session=False)).rowcount == 1
    session.commit()
    return ok


def _refund(session, user, known: bool) -> None:
    count, _ = _allowance(known)
    session.execute(update(UserMfa).where(UserMfa.user_id == user.id, count > 0).values(
        {count: count - 1}).execution_options(synchronize_session=False))
    session.commit()


def forgive_codes(session, user) -> None:
    """The person changed their password and gave a code with it, so whoever was
    guessing no longer has the password."""
    session.query(UserMfa).filter_by(user_id=user.id).update(
        {UserMfa.wrong: 0, UserMfa.known_wrong: 0}, synchronize_session=False)
    session.commit()
    with _counting:
        for ceiling in _ceilings.values():
            ceiling.reset(user.id)


def give_back(session, user) -> bool:
    """They reset their password with an emailed link, so whoever was guessing no
    longer has it: new browsers can be used again. A reset takes only the mailbox,
    so whoever reads it could guess for ever: at most two in any 30 days give tries
    back, the month itself runs on, and an address in doubt gives none (§4)."""
    lock(session, user)
    row = _row(session, user)
    if (row is None or row.confirmed_at is None or not link_reaches(user) or email_doubted(user)
            or (row.given_back_before is not None and _epoch(row.given_back_before)
                > (_now() - timedelta(days=_BUDGET_DAYS)).timestamp())
            or not (row.wrong or _ceilings[False].blocked(user.id))):
        session.rollback()
        return False
    row.wrong, row.given_back_before, row.given_back_at = 0, row.given_back_at, _now()
    session.commit()
    with _counting:
        _ceilings[False].reset(user.id)
    return True


def try_code(request, session, user, code: str) -> bool | None:
    """`verify`, counted: True, False, or None when there have been too many. A
    try counts before it is checked and is taken back if it was right, so
    parallel guesses can't get past the limit."""
    if is_recovery_code(code):
        return verify(session, user, code)
    browser = known_browser(request, session, user)
    known = browser is not None
    mine, ceiling = f"{user.id} {browser or client_ip(request)}", _ceilings[known]
    with _counting:
        if _codes.blocked(mine) or ceiling.blocked(user.id):
            return None
        reached = [_codes.record(mine), ceiling.record(user.id)]
    if not _spend(session, user, known):
        with _counting:
            _codes.take_back(mine)
            ceiling.take_back(user.id)
        return None
    if verify(session, user, code):
        with _counting:
            _codes.reset(mine)
            ceiling.take_back(user.id)
        _refund(session, user, known)
        return True
    row = _row(session, user)
    if row is not None and (row.known_wrong if known else row.wrong) >= _BUDGET[known]:
        _tell_stopped(session, user, known)
    elif any(reached):
        _tell_guessing(session, user)
    return False


def _tell_guessing(session, user) -> None:
    """Whoever guesses codes has the password already, so the person should know.
    One email a day at most; every time the limit is reached is logged."""
    told = session.query(AccountEvent.id).filter(
        AccountEvent.user_id == user.id, AccountEvent.action == "mfa_codes_blocked",
        AccountEvent.detail == "emailed", AccountEvent.at > _now() - timedelta(days=1)).first()
    mail = told is None and link_reaches(user)
    audit(session, user, "mfa_codes_blocked", None, "emailed" if mail else "")
    session.commit()
    if mail:
        _mail(user, "Someone is guessing codes for your Run·dere account",
              ("Someone gave the right password" if user.auth_source == "local"
               else "Someone signed in as you through your sign-in provider")
              + " and then too many wrong codes. They didn't get in, and have to wait before "
              "trying again. Unless it was you, your password "
              + ("" if user.auth_source == "local" else "there ")
              + "is known to someone: change it now.")


def _tell_stopped(session, user, known: bool) -> None:
    where = "browsers you have used before" if known else "browsers you haven't used before"
    audit(session, user, "mfa_codes_stopped", None, "known browsers" if known else "")
    session.commit()
    _mail(user, "Codes are paused on your Run·dere account",
          f"There were {_BUDGET[known]} wrong codes, each after "
          + ("the right password" if user.auth_source == "local"
             else "a sign-in through your sign-in provider")
          + f", so codes from {where} are refused for up to {_BUDGET_DAYS} days. A recovery code "
          "still signs you in. "
          + ("Changing your password under Account, with a code, ends the pause. So does resetting "
             "it with an emailed link, for new browsers and twice a month at most."
             if user.auth_source == "local" else
             "Change your password at that provider. Then setting up your authenticator app again "
             "under Account, with another recovery code, ends the pause."))
    _tell_admins(session, f"Someone who can sign in as {user.username} up to the second step gave "
                          f"{_BUDGET[known]} wrong codes. They didn't get in, and more are refused "
                          f"for now. Ask {user.username} to change their password"
                          + ("." if user.auth_source == "local" else " at the sign-in provider."))


def reauthenticate(request, session, user, password: str, code: str) -> str:
    """Before changing a password, an email or anything like it: the current
    password (a local account) and, for someone with a second step, a code.
    Returns what to tell them, or "" when it's them. With a second step on, the
    answer doesn't say which of the two was wrong (§4)."""
    from app import authn
    local = user.auth_source == "local"
    if not enrolled(session, user):
        ok = not local or authn.verify_password(password, user.password_hash)
        return "" if ok else "Current password is incorrect"
    wrong = "That password or code is incorrect" if local else "That code is incorrect"
    if local:
        key = f"{user.id} {known_browser(request, session, user) or client_ip(request)}"
        if not _passwords.allow(key):              # counted first, taken back if right
            return TOO_MANY
        if not authn.verify_password(password, user.password_hash):
            return wrong
        _passwords.forgive(key)
    ok = try_code(request, session, user, code)
    return TOO_MANY if ok is None else "" if ok else wrong


# --------------------------------------------------------------------------- setting it up
def begin(session, user) -> dict:
    """A new key for `user`, to show once: {key, svg}. The one they have now, if
    any, works until `finish`."""
    import segno
    lock(session, user)
    row = _row_or_new(session, user)
    key = base64.b32encode(secrets.token_bytes(20)).decode()
    row.pending_enc = secretbox.encrypt(key, _aad(row))
    session.commit()
    label = quote(f"Run·dere:{user.username}", safe=":")
    uri = f"otpauth://totp/{label}?" + urlencode({"secret": key, "issuer": "Run·dere"},
                                                 quote_via=quote)
    # Drawn here, in the page: no outside service sees the key (§4).
    svg = segno.make(uri, error="m").svg_inline(
        border=4, dark="#000", light="#fff", omitsize=True)
    return {"key": " ".join(key[i:i + 4] for i in range(0, 32, 4)), "svg": svg}


def finish(session, user, code: str, *, replacing: bool, link: str | None = None,
           proven: bool = False) -> list[str] | None:
    """Turn on the key from `begin` once `code` proves the app holds it; returns
    the recovery codes, or None when the code is wrong. `link`: the one-time
    setup link this set-up needs, spent in the same statement. `proven`: without
    a link, does the session show it's them (§3.1)? A link says so itself. Ends every
    session: the caller starts a new one, which has passed a second step."""
    from app import authn
    lock(session, user)
    row = _row(session, user)
    if row is None or not row.pending_enc:
        session.rollback()
        return None
    try:
        step = _match(secretbox.decrypt(row.pending_enc, _aad(row)), _clean(code))
    except secretbox.SecretError as err:
        log.error("a second step can't be set up: %s", err)
        step = None
    if step is None:
        session.rollback()
        return None
    where = [UserMfa.id == row.id, UserMfa.pending_enc == row.pending_enc]
    # Someone half signed in can only ever set up a FIRST second step.
    where.append(UserMfa.confirmed_at.isnot(None) if replacing else UserMfa.confirmed_at.is_(None))
    if link is not None:
        where += [UserMfa.link_hash == _hash(link), UserMfa.link_expires_at > _now(),
                  *_usable_link(session)]
    done = session.execute(update(UserMfa).where(*where).values(
        secret_enc=row.pending_enc, pending_enc=None, confirmed_at=_now(), last_step=step,
        enrolment_id=secrets.token_hex(8),
        proven=UserMfa.link_proven if link is not None else proven, link_proven=False,
        link_hash=None, link_expires_at=None).execution_options(
            synchronize_session=False)).rowcount == 1
    if not done:
        session.rollback()
        return None
    codes = _new_recovery_codes(session, user)
    before = user.token_version
    authn.end_sessions(session, user)
    if required(session):
        # The tokens an admin chose to keep (§3) outlive this sign-out too.
        session.query(PersonalApiToken).filter(
            PersonalApiToken.user_id == user.id, PersonalApiToken.mfa_waived.is_(True),
            PersonalApiToken.token_version == before).update(
            {PersonalApiToken.token_version: user.token_version}, synchronize_session=False)
    audit(session, user, "mfa_replaced" if replacing else "mfa_set_up", user)
    from app import access_review
    access_review.step_proven(session, user)
    session.commit()
    if replacing:
        # It took a code of theirs, and a guess at the old key is worth nothing now.
        # For someone with no password here, it is what ends the pause (§4).
        forgive_codes(session, user)
    _mail(user, "A second step was set up on your Run·dere account",
          "Signing in now also needs a code from the authenticator app that was just set up. "
          "Every other device was signed out.")
    return codes


_made = RateLimiter(3, 86400)      # new sets of recovery codes per account


def new_recovery_codes(session, user) -> list[str] | None:
    """None when enough were made today."""
    if not _made.allow(user.id):
        return None
    codes = _new_recovery_codes(session, user)
    audit(session, user, "mfa_recovery_made", user)
    session.commit()
    return codes


def clear(session, user, *, actor: User | None, manager: bool = False) -> bool:
    """Remove `user`'s second step and end their sessions (§4.1). It gives
    whoever does it no way in: the password still stands, and where a second
    step is required, setting it up again takes the one-time link as well.
    WHO may do this is the caller's to check: the person, an admin, the
    operator (`actor` None), or with `manager` one of the household that manages the
    account (D-286)."""
    from app import authn
    lock(session, user)
    n = session.query(UserMfa).filter(
        UserMfa.user_id == user.id, UserMfa.confirmed_at.isnot(None)).delete(
        synchronize_session=False)
    session.query(MfaRecoveryCode).filter_by(user_id=user.id).delete(synchronize_session=False)
    if not n:
        session.rollback()
        return False
    authn.end_sessions(session, user)
    own = actor is not None and actor.id == user.id
    audit(session, user, "mfa_removed" if own else "household_step_cleared" if manager
          else "mfa_cleared", actor)
    session.commit()
    _mail(user, "The second step was removed from your Run·dere account",
          ("You removed it." if own else
           f"{'A manager of your household' if manager else 'Someone who looks after this server'} "
           "removed it, usually because of a lost phone.")
          + " Every device was signed out. If a second step is required here, you'll be asked "
            "to set it up again when you next sign in.")
    return True


# --------------------------------------------------------------------------- the one-time setup link
def link_reaches(user) -> bool:
    """Can the setup link be emailed to this person?"""
    from app.email import email_configured
    return bool(email_configured() and user.email)


_links = RateLimiter(3, 900)       # setup emails per account, so a sign-in can't flood a mailbox


def make_link(session, user, seconds: int, *, proven: bool) -> str:
    """A new one-time setup link's secret; an earlier one stops working. It
    never replaces the password: /second-step asks for both. `proven`: whoever
    gets it is the person: an admin hands it over, or their address isn't doubted."""
    lock(session, user)
    row = _row_or_new(session, user)
    opaque = secrets.token_urlsafe(32)
    row.link_hash, row.link_expires_at = _hash(opaque), _now() + timedelta(seconds=seconds)
    row.link_proven = proven
    session.commit()
    return opaque


def _usable_link(session) -> list:
    """Where a second step is required, only a link that shows who opened it."""
    return [UserMfa.link_proven.is_(True)] if required(session) else []


def link_url(base: str, opaque: str) -> str:
    """The secret rides after the `#`, which browsers don't send: it is in no
    request line, so in no server or proxy log."""
    return f"{base.rstrip('/')}/second-step/link#{opaque}"


def email_link(session, user) -> str:
    """Email the setup link. "sent", "recent" (enough were sent lately),
    "failed", "none" when no email reaches this person, or "held" when their
    address may not be theirs and a second step is required (§3.1)."""
    from app.email import send_email
    if not link_reaches(user):
        return "none"
    if email_doubted(user) and required(session):
        return "held"
    if not _links.allow(user.id):
        return "recent"
    # Read under the lock: a link that proves who opened it must never go to an
    # address changed a moment ago with only the password.
    lock(session, user)
    to, doubted = user.email, email_doubted(user)
    if not to or (doubted and required(session)):
        session.rollback()
        return "held" if to else "none"
    opaque = make_link(session, user, LINK_EMAILED, proven=not doubted)
    # Never built from the request: whoever has the password could send a false
    # Host header and have this email point at a server of theirs.
    if settings.public_base_url:
        how = f"Open this link in the browser you're signing in with:\n\n" \
              f"{link_url(settings.public_base_url, opaque)}"
    else:
        how = ("In the browser you're signing in with, go to /second-step/link on your "
               f"Run·dere server's address and paste this in:\n\n{opaque}")
    first, also, risk = (
        ("with the right password", "your password", "knows your password")
        if user.auth_source == "local" else
        ("through your sign-in provider", "that sign-in", "can use your account there"))
    ok = send_email(to, "Set up your second step for Run·dere",
                    f"Someone signed in to Run·dere as {user.username} {first}, "
                    f"and needs to set up a second step.\n\n{how}\n\nIt works once, for an hour, "
                    f"and only together with {also}.\n\nIf this wasn't you, don't open or "
                    f"share it: someone {risk}. Change your password now.")
    return "sent" if ok else "failed"


_reminders = RateLimiter(1, 86400)


def remind(session) -> int:
    """Email those who sign in with a password and have no second step yet. No
    link in it: that comes when they sign in."""
    from app.email import send_email
    n, must = 0, required(session)
    for user in session.query(User).filter(User.is_active.is_(True), User.auth_source == "local"):
        if (enrolled(session, user) or not link_reaches(user) or email_doubted(user)
                or not _reminders.allow(user.id)):
            continue
        n += bool(send_email(user.email, "Set up your second step for Run·dere", (
            f"The account {user.username} has no second step yet. "
            + ("Your server needs one: sign in as usual and you'll be shown how."
               if must else "Sign in and set one up under Account.")
            + " Until then, someone who can read your email could do it instead of you.")))
    return n


def link_waiting(session, user) -> bool:
    """Has this person an unused, unexpired setup link already?"""
    return session.query(UserMfa.id).filter(
        UserMfa.user_id == user.id, UserMfa.link_hash.isnot(None),
        UserMfa.link_expires_at > _now(), *_usable_link(session)).first() is not None


def link_user(session, opaque: str | None) -> User | None:
    """Whose unused, unexpired setup link this is."""
    if not opaque:
        return None
    row = session.query(UserMfa).filter(UserMfa.link_hash == _hash(opaque[:200]),
                                        UserMfa.link_expires_at > _now(),
                                        *_usable_link(session)).one_or_none()
    return session.get(User, row.user_id) if row is not None else None


# --------------------------------------------------------------------------- half signed in
PENDING_COOKIE, PENDING_TYP = "rundere_second_step", "second_step"
LINK_COOKIE = "rundere_setup_link"
CODE, SETUP, PASSWORD = "code", "setup", "password"
# Five minutes to type a code. Setting up can mean installing an app and
# finding an email first, so it gets longer; it opens nothing either way.
_TTL = {CODE: 300, SETUP: 1800, PASSWORD: 1800}


def start(session, user, *, fresh: bool = False, turn_on: bool = False, nxt: str = "",
          sso: dict | None = None, choose_password: bool = False, passed: bool = False):
    """The first step was right: hand over the half-signed-in cookie. Returns
    (purpose, set_cookie). `fresh`: this request just made the account, so
    nobody else can hold its password and no link is needed. `turn_on`: the
    first admin asked for a second step from everyone; it starts once theirs
    works. `nxt`: the page they were going to, for the setup link to go back to.
    `sso`: what this SSO sign-in changes on the account once it is complete (§5).
    `choose_password`: all that is left is a password of their own (§4.2);
    `passed` says what came before it."""
    from app import authn
    purpose = PASSWORD if choose_password else CODE if enrolled(session, user) else SETUP
    now = int(time.time())
    token = authn.jwt_encode({
        "typ": PENDING_TYP, "sub": user.id, "ver": user.token_version, "pu": purpose,
        "fr": bool(fresh), "on": bool(turn_on),
        "nx": nxt if len(nxt) <= 1500 else "/",        # a cookie holds about 4 kB
        "sso": sso, "mf": bool(passed), "iat": now, "exp": now + _TTL[purpose]})

    def set_cookie(response) -> None:
        response.set_cookie(PENDING_COOKIE, token, max_age=_TTL[purpose], httponly=True,
                            secure=settings.auth_cookie_secure, samesite="lax",
                            path="/second-step")
    return purpose, set_cookie


def pending(request, session) -> tuple[User, dict] | None:
    """Who is half signed in on this browser, and what is left to do."""
    from app import authn
    claims = authn.jwt_decode(request.cookies.get(PENDING_COOKIE, "") or "")
    if not claims or claims.get("typ") != PENDING_TYP or _off():
        return None
    user = session.get(User, claims.get("sub"))
    if user is None or not user.is_active or claims.get("ver") != user.token_version:
        return None
    if claims.get("pu") == PASSWORD:
        return (user, claims) if authn.must_choose_password(user) else None
    # Set up (or cleared) in the meantime: start again with the password.
    if (claims.get("pu") == CODE) != enrolled(session, user):
        return None
    return user, claims


def clear_cookies(response) -> None:
    response.delete_cookie(PENDING_COOKIE, path="/second-step")
    response.delete_cookie(LINK_COOKIE, path="/")


# --------------------------------------------------------------------------- identity providers
# `amr` values from RFC 8176 §2 (Authentication Method Reference Values). Only
# `mfa` says by itself that more than one factor was used. A provider may list
# the methods instead: a password and something the person has counts, one
# method alone doesn't. The rest (`mca`, `rba`, `geo`, `user`, `sms`, …) don't
# prove a second factor, and an unknown value never counts.
_AMR_MULTI = "mfa"
_AMR_PASSWORD = "pwd"
_AMR_HAS = frozenset({"otp",       # one-time password (RFC 4226, RFC 6238)
                      "hwk",       # proof of possession of a hardware-secured key
                      "sc"})       # smart card


def provider_used_one(claims: dict) -> bool:
    """Did the provider ask for a second step? Its token says so, or an admin
    states that it always does (TX_OIDC_MFA_TRUSTED). Never assumed (§5)."""
    if settings.oidc_mfa_trusted:
        return True
    amr = claims.get("amr")
    if not isinstance(amr, list):
        return False
    used = {v for v in amr if isinstance(v, str)}
    return _AMR_MULTI in used or (_AMR_PASSWORD in used and bool(used & _AMR_HAS))


# --------------------------------------------------------------------------- log, mail, keys
def audit(session, user: User, action: str, actor: User | None, detail: str = "") -> None:
    session.add(AccountEvent(user_id=user.id, actor_id=actor.id if actor else None,
                             action=action, detail=detail or None))


def _mail(user: User, subject: str, body: str) -> None:
    from app.authn import who_helps
    from app.email import send_email
    if user.email:
        send_email(user.email, subject,
                   f"{body}\n\nAccount: {user.username}\n\nIf this wasn't you, change your "
                   f"password{'' if user.auth_source == 'local' else ' at your sign-in provider'} "
                   f"and tell {who_helps(user)}.")


def rotate(session) -> int:
    """Re-encrypt every key with the newest TX_SECRETS_KEYS key (D-151)."""
    newest, n = secretbox.keyring()[0][0], 0
    for row in session.query(UserMfa).all():
        for column in ("secret_enc", "pending_enc"):
            value = getattr(row, column)
            if value and secretbox.key_id(value) != newest:
                setattr(row, column, secretbox.encrypt(secretbox.decrypt(value, _aad(row)),
                                                       _aad(row)))
                n += 1
    session.flush()
    return n
