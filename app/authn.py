"""Yonder 4.0 auth core (Phase 1a — SPEC-4 Workstream B, D-111/D-113).

Dependency-free by design, matching app/auth.py's hand-rolled-HMAC ethos:

- **passwords**: hashlib.scrypt (stdlib), stored as
  ``scrypt$<n>$<r>$<p>$<salt_hex>$<dk_hex>``.
- **access / web tokens**: hand-rolled **HS256 JWT** (stdlib hmac/hashlib/
  base64), signed with ``TX_JWT_SECRET``. Stateless; every token carries a
  ``ver`` claim = ``User.token_version`` so bumping the version invalidates all
  outstanding tokens ("sign out everywhere").
- **refresh tokens**: opaque random secret handed to the client; only its
  sha256 is persisted (``RefreshToken.token_hash``). Rotated on every use.

Providers all resolve to a Yonder ``User`` → one uniform token flow (D-111):
``local`` (username+password, here), ``proxy`` (trusted reverse-proxy header,
D-113, off by default), ``oidc`` (Phase 1b, Authlib — not here).

Phase 1a establishes **authentication** (who you are) only; per-user data
**isolation** is Phase 2.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from datetime import datetime, timedelta, timezone

from fastapi import Request
from sqlalchemy import func

from app.config import settings
from app.models import AccountEvent, PasswordResetToken, RefreshToken, TravelerIdentity, User

# A process-stable fallback key so dev/first-run works before TX_JWT_SECRET is
# set. Prod MUST set the secret (else tokens die on every restart).
_EPHEMERAL_SECRET = secrets.token_hex(32)

_PROXY_HEADERS = ("x-authentik-username", "x-forwarded-user",
                  "x-auth-request-user", "remote-user")

_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2 ** 14, 8, 1
# Verified against when the username doesn't exist, so an unknown name costs the
# same scrypt as a wrong password and response times don't reveal which
# usernames exist (YONDER-293). Made on first use: start-up stays fast.
_DUMMY_HASH: str | None = None


def _secret() -> str:
    return settings.jwt_secret or _EPHEMERAL_SECRET


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_aware(dt: datetime) -> datetime:
    """SQLite hands back naive datetimes; treat them as UTC so comparisons with
    an aware _now() don't raise."""
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------- passwords
def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R,
                        p=_SCRYPT_P, dklen=32)
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str | None) -> bool:
    if not stored or not stored.startswith("scrypt$"):
        return False
    try:
        _, n, r, p, salt_hex, dk_hex = stored.split("$")
        dk = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt_hex),
                            n=int(n), r=int(r), p=int(p), dklen=len(dk_hex) // 2)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(dk.hex(), dk_hex)


# --------------------------------------------------------------------------- JWT (HS256)
def _b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _b64u_dec(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def digest(kind: str, facts: list) -> str:
    """A keyed fingerprint of `facts`: comparable, and it gives none away."""
    return hmac.new(_secret().encode(), json.dumps([kind, facts], default=str).encode(),
                    hashlib.sha256).hexdigest()[:40]


def jwt_encode(claims: dict) -> str:
    header = _b64u(b'{"alg":"HS256","typ":"JWT"}')
    payload = _b64u(json.dumps(claims, separators=(",", ":")).encode())
    sig = hmac.new(_secret().encode(), f"{header}.{payload}".encode(),
                   hashlib.sha256).digest()
    return f"{header}.{payload}.{_b64u(sig)}"


def jwt_decode(token: str) -> dict | None:
    """Verify signature + expiry; return claims or None."""
    try:
        header, payload, sig = token.split(".")
    except (ValueError, AttributeError):
        return None
    expected = hmac.new(_secret().encode(), f"{header}.{payload}".encode(),
                        hashlib.sha256).digest()
    if not hmac.compare_digest(_b64u(expected).encode(), sig.encode("utf-8", "replace")):
        return None
    try:
        claims = json.loads(_b64u_dec(payload))
    except (ValueError, TypeError):
        return None
    exp = claims.get("exp")
    if exp is not None and time.time() > float(exp):
        return None
    return claims


# `mfa` (D-287): did this sign-in pass a second step? Every issuer says so
# explicitly; one that doesn't issues a session that opens nothing where a second
# step is needed.
def _token(user: User, typ: str, ttl: int, mfa: bool = False) -> str:
    now = int(time.time())
    return jwt_encode({"sub": user.id, "username": user.username,
                       "adm": bool(user.is_admin), "ver": user.token_version,
                       "typ": typ, "mfa": bool(mfa), "iat": now, "exp": now + ttl})


def issue_access_token(user: User, *, mfa: bool = False) -> str:
    return _token(user, "access", settings.jwt_access_ttl_seconds, mfa)


def issue_web_token(user: User, *, mfa: bool = False) -> str:
    # A random id makes each web session's token unique, so signing one out
    # (below) never ends another issued in the same second.
    now = int(time.time())
    return jwt_encode({"sub": user.id, "username": user.username,
                       "adm": bool(user.is_admin), "ver": user.token_version,
                       "typ": "web", "mfa": bool(mfa), "iat": now,
                       "exp": now + settings.jwt_web_ttl_seconds,
                       "jti": secrets.token_urlsafe(12)})


def deletion_pending(user) -> bool:
    """Is this account locked, waiting to be deleted (D-242)?"""
    return getattr(user, "deletion_due_at", None) is not None


# D-242: all a locked account can open (SPEC-13 §3.3): the page with the date
# and the cancel button, the export, and the confirmation the export needs.
LOCKED_PATHS = ("/account/delete", "/account/export", "/account/confirm", "/logout")
DELETION_PENDING = ("this account is waiting to be deleted; sign in on the web to "
                    "cancel or to export your data")


def locked_out(user, path: str) -> bool:
    """Is this a locked account asking for something other than its one page?"""
    return deletion_pending(user) and not path.startswith(LOCKED_PATHS)


# --------------------------------------------------------------------------- signed-out web sessions
# Web sessions are stateless JWTs, so signing out only cleared the browser's
# cookie: a copy taken earlier kept working until it expired (SPEC-13 §4.1, "a
# stolen web session"). Signing out now also records the token here until its
# expiry. Kept in memory: the image runs one process (as the archive builds
# assume, SPEC-13 §2.5), and a restart forgets the list, which leaves a copied
# cookie no worse off than before. "Sign out everywhere" (token_version) is
# still the durable way to end every session.
_SIGNED_OUT: dict[str, int] = {}


def _token_key(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def sign_out_web_token(token: str | None) -> None:
    claims = jwt_decode(token or "")
    if not claims or claims.get("typ") != "web":
        return
    now = int(time.time())
    for key in [k for k, exp in _SIGNED_OUT.items() if exp <= now]:   # forget expired ones
        _SIGNED_OUT.pop(key, None)
    _SIGNED_OUT[_token_key(token)] = int(claims.get("exp") or now)


def user_from_token(session, token: str, kinds: tuple[str, ...] = ("access", "web"),
                    audiences: set[str] | None = None) -> User | None:
    """Resolve a Yonder JWT to its user. An `oauth` token (YONDER-107) must also
    name an audience in `audiences` (when given) and a grant that is still live."""
    claims = jwt_decode(token)
    if not claims or claims.get("typ") not in kinds:
        return None
    if claims.get("typ") == "web" and _token_key(token) in _SIGNED_OUT:
        return None                               # this browser session signed out
    user = session.get(User, claims.get("sub"))
    if user is None or not user.is_active:
        return None
    if claims.get("ver") != user.token_version:   # revoked via "sign out everywhere"
        return None
    # D-242: an account waiting to be deleted is locked. Only the web session
    # still resolves, and the web gate lets it reach one page (SPEC-13 §3.3).
    if deletion_pending(user) and claims.get("typ") != "web":
        return None
    if claims.get("typ") == "oauth":
        from app import oauth
        if audiences is not None and claims.get("aud") not in audiences:
            return None
        grant = oauth.live_grant(session, claims, user)
        if grant is None:
            return None
        passed, began = grant.mfa, grant.created_at      # the row decides, not the token
    else:
        passed, began = claims.get("mfa") is True, claims.get("iat")
    from app import second_step
    return user if second_step.passes(session, user, passed, began=began or 0) else None


def user_from_bearer(session, token: str, request=None) -> User | None:
    """A bearer credential → user: a personal API token (`ypat_…`), or a JWT of
    kind access / oauth (YONDER-107). The CLI-minted `api` kind is no longer
    accepted (D-205): it could only be revoked by a password reset."""
    from app import oauth
    if token.startswith(oauth.PAT_PREFIX):
        return oauth.pat_user(session, token)
    auds = oauth.audiences(request) if request is not None else None
    return user_from_token(session, token, kinds=("access", "oauth"), audiences=auds)


# Machine endpoints (YONDER-107/109): reached from the open internet without the
# Authentik forward-auth, so an identity header on them is never trusted — even
# with TX_AUTH_PROXY_HEADER_TRUST on (Traefik strips it there too).
_MACHINE_EXACT = {"/mcp", "/oauth/token", "/oauth/register", "/oauth/revoke"}
_MACHINE_PREFIX = ("/mcp/", "/api/", "/.well-known/")


def is_machine_path(path: str) -> bool:
    return path in _MACHINE_EXACT or path.startswith(_MACHINE_PREFIX)


# --------------------------------------------------------------------------- refresh tokens
def _hash_opaque(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def create_refresh_token(session, user: User, user_agent: str | None = None, *,
                         mfa: bool = False) -> str:
    opaque = "ytr_" + secrets.token_hex(32)
    session.add(RefreshToken(
        user_id=user.id, token_hash=_hash_opaque(opaque),
        expires_at=_now() + timedelta(seconds=settings.jwt_refresh_ttl_seconds),
        user_agent=(user_agent or "")[:256] or None, mfa=bool(mfa),
    ))
    session.commit()
    return opaque


def consume_refresh_token(session, opaque: str) -> User | None:
    """Validate AND rotate: the presented token is revoked; the caller issues a
    fresh one, copying `user.passed_second_step` (D-287). Returns the owning
    user, or None if invalid/expired/revoked, the user is gone/inactive, or a
    second step is needed and this sign-in began without one. Refresh rows
    carry no token_version: every bump
    goes through end_sessions(), which revokes them."""
    row = session.query(RefreshToken).filter_by(token_hash=_hash_opaque(opaque)).one_or_none()
    if row is None or row.revoked_at is not None:
        return None
    if _now() > _as_aware(row.expires_at):
        return None
    user = session.get(User, row.user_id)
    if user is None or not user.is_active or deletion_pending(user):   # locked: D-242
        return None
    from app import second_step
    if not second_step.passes(session, user, row.mfa, began=row.issued_at):
        return None
    row.revoked_at = _now()
    session.commit()
    return user


def refresh_needs_second_step(session, opaque: str) -> bool:
    """Is a second step why this refresh token stopped working (D-287)? Only
    someone holding the token can ask."""
    from app import second_step
    row = session.query(RefreshToken).filter_by(token_hash=_hash_opaque(opaque)).one_or_none()
    user = session.get(User, row.user_id) if row is not None and not row.mfa else None
    return user is not None and user.is_active and not second_step.passes(session, user, False)


def refresh_owner_pending(session, opaque: str) -> bool:
    """Does this refresh token, live or revoked, belong to an account that is
    waiting to be deleted (D-242)? Only someone holding the token can ask."""
    row = session.query(RefreshToken).filter_by(token_hash=_hash_opaque(opaque)).one_or_none()
    user = session.get(User, row.user_id) if row is not None else None
    return user is not None and user.is_active and deletion_pending(user)


def end_sessions(session, user: User) -> None:
    """Sign the user out everywhere: bump token_version (every JWT, OAuth grant
    and personal API token dies with it) AND revoke their refresh tokens, which
    don't carry the version — without this a stolen app refresh token outlived a
    password reset (YONDER-293). The caller commits."""
    user.token_version += 1
    (session.query(RefreshToken)
     .filter(RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None))
     .update({RefreshToken.revoked_at: _now()}, synchronize_session=False))


def revoke_refresh_token(session, opaque: str) -> bool:
    row = session.query(RefreshToken).filter_by(token_hash=_hash_opaque(opaque)).one_or_none()
    if row is None or row.revoked_at is not None:
        return False
    row.revoked_at = _now()
    session.commit()
    return True


# --------------------------------------------------------------------------- providers
def _dummy() -> str:
    global _DUMMY_HASH
    _DUMMY_HASH = _DUMMY_HASH or hash_password(secrets.token_hex(8))
    return _DUMMY_HASH


class TurnedOff(Exception):
    """The right password, for an account a manager of its household turned off."""


def authenticate_local(session, username: str, password: str, *, say_off: bool = False) -> User | None:
    """`say_off`: raise TurnedOff instead of None for that account, once the password is
    right. Either way one password is checked, so the time taken tells nothing."""
    user = session.query(User).filter_by(username=username).one_or_none()
    if user is not None and say_off and not user.is_active and user.auth_source == "local":
        from app.models import HouseholdMember
        off = session.query(HouseholdMember.user_id).filter(
            HouseholdMember.user_id == user.id, HouseholdMember.turned_off.is_(True)).first()
        if verify_password(password, user.password_hash or _dummy()) and off:
            raise TurnedOff
        return None
    if user is None or not user.is_active or user.auth_source != "local":
        verify_password(password, _dummy())
        return None
    if not verify_password(password, user.password_hash):
        return None
    return user


def _proxy_identity(request) -> str | None:
    primary = (settings.auth_proxy_header or "").lower()
    for h in ([primary] if primary else []) + list(_PROXY_HEADERS):
        v = request.headers.get(h)
        if v and v.strip():
            return v.strip()
    return None


class SSOLinkConflict(Exception):
    """The IdP username belongs to an account already linked to a different
    OIDC subject — refuse rather than sign the caller in as that account."""


NAME_IN_USE = ("Your username is already used here by an account that isn't connected to your single "
               "sign-on. If that account is yours, sign in with its password and connect it under "
               "Account. If that isn't possible, or it isn't yours, ask whoever looks after this server.")


def named_by_a_manager(session, user: User) -> bool:
    """A household manager chose this account's username, and no provider or proxy has
    vouched for it: a matching name there says nothing about whose it is (SPEC-16 §4.1),
    also once it was released. Otherwise a manager could prepare an account for whoever
    signs in by that name later. An admin can say that it is theirs."""
    mark = _mark(session, user)
    return mark is not None and not mark.sso_ok and not user.external_subject


def _mark(session, user):
    from app.models import AccountMark
    return session.get(AccountMark, user.id, populate_existing=True)


def provision_oidc_user(session, *, sub: str, username: str, email: str | None = None,
                        is_admin: bool = False) -> User | None:
    """Find-or-provision the User for an OIDC subject (Phase 1b, D-118). Matches
    on external_subject `oidc:<sub>` (or a same-named local account being adopted
    by SSO). Returns None if the user is unknown and auto-create is off."""
    user = find_oidc_user(session, sub=sub, username=username)
    if user is not None:
        return link_oidc_user(session, user, sub=sub, email=email, is_admin=is_admin)
    if not settings.oidc_auto_create:
        return None
    # Signed themselves up via SSO: private (D-220), and asked at first
    # sign-in whether to opt in to sharing with admins (4.1).
    user = User(username=username, email=email, auth_source="oidc",
                external_subject=f"oidc:{sub}", is_admin=is_admin, sharing_prompt=True,
                share_with_admins=False)
    session.add(user)
    session.commit()
    session.refresh(user)
    if is_admin:
        from app import second_step
        second_step.admin_made(session, user, None)
    user.just_created = True
    return user


def find_oidc_user(session, *, sub: str, username: str) -> User | None:
    """The account an SSO sign-in is for. Changes nothing."""
    subject = f"oidc:{sub}"
    # Subject first: once linked, the IdP subject is the identity (YONDER-143).
    # Only then fall back to adopting a same-named account — and never one that
    # is already bound to a DIFFERENT OIDC subject, or a renamed/recycled IdP
    # username would sign in as someone else.
    user = session.query(User).filter_by(external_subject=subject).one_or_none()
    if user is None:
        user = session.query(User).filter_by(username=username).one_or_none()
        if user is not None and (user.external_subject or "").startswith("oidc:"):
            raise SSOLinkConflict(username)
    return user


def link_oidc_user(session, user: User, *, sub: str, email: str | None = None,
                   is_admin: bool = False) -> User:
    """What an SSO sign-in changes on an account that was already here. Call it
    only once that sign-in is complete, any second step included (SPEC-17 §5)."""
    subject = f"oidc:{sub}"
    owner = session.query(User).filter_by(external_subject=subject).one_or_none()
    if ((owner is not None and owner.id != user.id)
            or (user.external_subject or subject).startswith("oidc:")
            and user.external_subject not in (None, subject)):
        raise SSOLinkConflict(user.username)               # linked elsewhere meanwhile
    # Existing account: adopt the SSO subject, fill a missing email, and allow an
    # UP-grade to admin from the mapped group — never an automatic downgrade.
    # A proxy-header link came from the same IdP username, so SSO takes it over.
    if user.external_subject != subject:
        if _mark(session, user) is not None:
            end_sessions(session, user)       # whoever chose its password may be in still
        user.external_subject = subject
        session.add(AccountEvent(user_id=user.id, actor_id=user.id, action="sso_linked"))
    # SPEC-17 §5 (D-287): this account signs in with SSO now, so the password it
    # had before stops working, on every address: it would go around the
    # provider's second step. Done here, at an SSO sign-in that worked, never by
    # the upgrade, so nobody loses their only way in. The hash stays: an admin
    # can turn passwords back on (`password_kept`).
    if user.auth_source == "local" and not user.password_kept:
        user.auth_source = "oidc"
    if email and not user.email:
        user.email, user.email_unproven_at = email, None
    if named := is_admin and not user.is_admin:
        from app import managed_accounts
        managed_accounts.by_admin(session, user.id, None)     # D-286
        user.is_admin = True
        session.add(AccountEvent(user_id=user.id, actor_id=None, action="admin_on", detail="sso"))
    session.commit()
    if named:
        from app import second_step
        second_step.admin_made(session, user, None)
    return user


def resolve_proxy_user(session, request) -> User | None:
    """D-113: trust the reverse proxy's identity header (Authentik etc.) and
    auto-provision/link a User. Only reached when auth_proxy_header_trust is on
    — and it must only be enabled where the proxy sets the header and strips any
    client-supplied copy, or a client could spoof any identity.

    Where a second step is needed and an admin hasn't said the proxy asks for
    one (D-287), the header is only the first step: /login takes it from there."""
    from app import second_step
    passed = settings.auth_proxy_mfa_trusted
    user = proxy_account(session, request,
                         create=passed or not second_step.required(session))
    if user is None or must_choose_password(user):
        return None
    return user if second_step.passes(session, user, passed) else None


def proxy_account(session, request, *, create: bool = True) -> User | None:
    """The account the proxy's header names, second step or not."""
    name = _proxy_identity(request)
    if not name:
        return None
    subject = f"proxy:{name}"
    # Subject first, then username — never both at once, which 500s when they
    # match two different accounts (YONDER-143).
    user = (session.query(User).filter_by(external_subject=subject).one_or_none()
            or session.query(User).filter_by(username=name).one_or_none())
    if user is None:
        if not create:
            return None
        user = User(username=name, auth_source="proxy", external_subject=subject,
                    is_active=True, is_admin=settings.auth_proxy_auto_admin, sharing_prompt=True,
                    share_with_admins=False)                     # private (D-220)
        session.add(user)
        session.commit()
        if user.is_admin:
            from app import second_step
            second_step.admin_made(session, user, None)
        user.just_created = True
    elif named_by_a_manager(session, user):
        return None
    # A deactivated account stays out even when the proxy vouches for the name
    # (YONDER-293): every other sign-in path checks is_active too.
    return user if user.is_active else None


def proxy_name_in_use(session, request) -> bool:
    """Why the proxy's name opened nothing: a household's manager chose that username."""
    name = _proxy_identity(request)
    user = session.query(User).filter_by(username=name).one_or_none() if name else None
    return user is not None and named_by_a_manager(session, user)


def resolve_user(session, request) -> User | None:
    """The one request→user resolver used by the web gate and the API. Order:
    bearer token (JWT or personal API token) → session cookie (web token) →
    trusted proxy header (browser routes only, never machine endpoints)."""
    authz = request.headers.get("authorization", "")
    if authz[:7].lower() == "bearer ":
        u = user_from_bearer(session, authz[7:].strip(), request)
        if u:
            return u
    cookie = request.cookies.get(settings.auth_cookie_name)
    if cookie:
        u = user_from_token(session, cookie, kinds=("web", "access"))
        if u:
            return u
    if settings.auth_proxy_header_trust and not is_machine_path(request.url.path):
        return resolve_proxy_user(session, request)
    return None


# --------------------------------------------------------------------------- cookie + FastAPI deps
def set_session_cookie(response, token: str) -> None:
    response.set_cookie(
        settings.auth_cookie_name, token, max_age=settings.jwt_web_ttl_seconds,
        httponly=True, secure=settings.auth_cookie_secure, samesite="lax", path="/")


def clear_session_cookie(response) -> None:
    response.delete_cookie(settings.auth_cookie_name, path="/")


def web_session_user(session, request) -> User | None:
    """Who is signed in in this BROWSER: the web session, or the trusted proxy.
    Never a bearer credential, which would let one token make another (D-287)."""
    if request.headers.get("authorization"):
        return None
    cookie = request.cookies.get(settings.auth_cookie_name)
    user = user_from_token(session, cookie, kinds=("web",)) if cookie else None
    if user is None and settings.auth_proxy_header_trust:
        user = resolve_proxy_user(session, request)
    return user


def current_user_optional(request: "Request") -> "User | None":
    """FastAPI dependency: the authenticated user, or None. Prefers the user the
    web gate already resolved onto request.state (one lookup per request).

    `request` MUST be annotated `Request` — without the annotation FastAPI reads
    it as a query parameter and every call 422s."""
    user = _resolved(request)
    # D-242: outside its one page a locked account is nobody. The web gate
    # already holds it there; this covers the routes the gate leaves public
    # (`/api/v1/auth/…`), which a locked web session could otherwise reach.
    if user is not None and locked_out(user, request.url.path):
        return None
    return user


def _resolved(request: "Request") -> "User | None":
    from app.db import SessionLocal
    cached = getattr(request.state, "user", None)
    if cached is not None:
        return cached
    with SessionLocal() as session:
        user = resolve_user(session, request)
        if user is not None:
            session.expunge(user)
        return user


def _deletion_pending_error():
    from fastapi import HTTPException

    class DeletionPending(HTTPException):
        """403 for a locked account (D-242). app/main.py answers it with
        `{"detail": …, "deletion_pending": true}`."""
        def __init__(self):
            super().__init__(status_code=403, detail=DELETION_PENDING)
    return DeletionPending


DeletionPending = _deletion_pending_error()


def is_first_party(request) -> bool:
    """Was this request made by Yonder itself — the web session cookie, the
    app's own login token (`typ="access"`, from /api/v1/auth/login|refresh), or
    an OAuth token issued to the built-in app client (D-194, YONDER-235)?
    Connected apps / agents (other OAuth clients) and personal API tokens are
    NOT: they may use the user's data, but must not
    change the account's own settings (sharing with admins, email). YONDER-101.
    This only classifies the credential; validity is current_user's job."""
    authz = request.headers.get("authorization", "")
    if authz[:7].lower() == "bearer ":
        claims = jwt_decode(authz[7:].strip()) or {}
        if claims.get("typ") == "oauth":
            from app import oauth
            from app.db import SessionLocal
            with SessionLocal() as session:
                return oauth.first_party_client(session, claims.get("cid"))
        return claims.get("typ") == "access"
    return bool(request.cookies.get(settings.auth_cookie_name))


def is_connected_app(request) -> bool:
    """Does this request carry the token of a connected assistant or another app (an
    OAuth client that isn't the built-in one)? Narrower than `not is_first_party`: a
    personal API token, which the person made for their own scripts, isn't one."""
    authz = request.headers.get("authorization", "")
    if authz[:7].lower() != "bearer ":
        return False
    claims = jwt_decode(authz[7:].strip()) or {}
    return claims.get("typ") == "oauth" and not is_first_party(request)


def refuse_connected_apps(request: "Request") -> None:
    """FastAPI dependency for what sends a person's data off this server: only they
    decide that, not an assistant that may have read somebody else's words."""
    from fastapi import HTTPException
    if is_connected_app(request):
        raise HTTPException(status_code=403, detail="do this in the Run·dere app or on the "
                            "web — connected assistants and apps can't")


def by_own_hand(request) -> bool:
    """Is the person themself acting, in the browser or the app? False for a
    connected assistant's token or a personal API token, which can't agree to
    anything for them (D-289). Without a bearer token it is a browser: a session
    cookie or the sign-in proxy (which `is_first_party` doesn't know)."""
    if request.headers.get("authorization", "")[:7].lower() == "bearer ":
        return is_first_party(request)
    return True


def own_hand(request: "Request") -> bool:
    """`by_own_hand` as a FastAPI dependency."""
    return by_own_hand(request)


def first_party_user(request: "Request") -> "User":
    """FastAPI dependency: an authenticated user on a first-party credential
    (403 for connected apps and API tokens)."""
    from fastapi import HTTPException
    user = current_user(request)
    if not is_first_party(request):
        raise HTTPException(status_code=403, detail="change this in the Run·dere app or on "
                            "the web — connected apps and API tokens can't")
    return user


def current_user(request: "Request") -> "User":
    """FastAPI dependency: require an authenticated user (401 otherwise)."""
    from fastapi import HTTPException
    user = _resolved(request)
    if user is None:
        raise HTTPException(status_code=401, detail="authentication required")
    if locked_out(user, request.url.path):
        raise DeletionPending()
    return user


def _web_session(request: "Request") -> bool:
    """Did this request come from a browser's web session (or the trusted
    proxy), not from an app? A bearer credential, or an app's access token
    sent as the session cookie, is not a web session."""
    if request.headers.get("authorization"):
        return False
    claims = jwt_decode(request.cookies.get(settings.auth_cookie_name, "") or "")
    if claims:
        return claims.get("typ") == "web"
    return bool(settings.auth_proxy_header_trust)


def require_admin(request: "Request") -> "User":
    """FastAPI dependency: require an authenticated admin (403 otherwise), on
    the WEB. Every route behind it is an admin page (Users, server mail,
    notifications, AI); none is for the apps, which use /api/v1. Taking an app
    token here let a stolen admin app token create an admin with a password of
    its choosing, or reset anyone's, which also reached around the web-only
    rule for deleting accounts (SPEC-13 §3.6, §3.7, D-242)."""
    from fastapi import HTTPException
    user = current_user(request)
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="admin only")
    if settings.auth_required and not _web_session(request):
        raise HTTPException(status_code=403, detail="this is only available on the web")
    return user


# --------------------------------------------------------------------------- onboarding (D-117)
def user_count(session) -> int:
    return session.query(User).count()


def create_user(session, username: str, password: str | None = None, *,
                email: str | None = None, is_admin: bool = False,
                auth_source: str = "local", traveler_id: int | None = None,
                external_subject: str | None = None,
                sharing_prompt: bool = False, by: User | None = None,
                given_password: bool = False, doubted: bool = False) -> User:
    """Raises TravellerTaken when `traveler_id` already has an account.

    `by`: the admin making it for someone. They know this password, so the
    person chooses their own at the first sign-in (SPEC-17 §4.2). The same for
    `given_password`, from the command line, where no admin is signed in.
    `doubted`: that admin had given only a password, so the address may be a
    thief's and takes a proven admin's word once a second step is required (§3.1)."""
    if traveler_id is not None:
        _claim_traveller(session, traveler_id)
    # Every new account starts private, whoever creates it (D-220).
    user = User(username=username.strip(), email=(email or "").strip() or None,
                password_hash=hash_password(password) if password else None,
                is_admin=is_admin, auth_source=auth_source,
                traveler_id=traveler_id, external_subject=external_subject,
                sharing_prompt=sharing_prompt, share_with_admins=False)
    user.password_chosen_by = ("other" if password and (by is not None or given_password)
                               else None)
    if doubted and user.email:
        user.email_unproven_at = _now()
    session.add(user)
    if traveler_id is not None:
        # D-289: a traveller who gets a login is asked on the trips they're on.
        from app.trips import who
        session.flush()                       # its id
        if session.query(User.id).filter(User.id != user.id).first() is None:
            who.first_account(session, traveler_id)
        who.login_added(session, traveler_id, user.id)
    session.commit()
    if by is not None:
        session.add(AccountEvent(user_id=user.id, actor_id=by.id, action="account_created"))
        session.commit()
    session.refresh(user)
    return user


def email_in_use(session, email: str, *, exclude_id: str | None = None) -> bool:
    """Emails are unique, case-insensitively: /forgot looks a user up by email,
    so two accounts sharing one would make that lookup ambiguous."""
    from sqlalchemy import func
    q = session.query(User).filter(func.lower(User.email) == email.strip().lower())
    if exclude_id:
        q = q.filter(User.id != exclude_id)
    return q.count() > 0


def email_problem(email: str | None) -> str | None:
    """Why `email` can't be an account's address, or None when it can."""
    email = (email or "").strip()
    if "@" not in email or " " in email or len(email) > 255:
        return "That doesn't look like an email address."
    return None


def needs_email(user) -> bool:
    """A local account must have an email (D-220): it is the only way a password
    reset reaches the person, since an admin never sees one for a private account.
    Until it has one, every web visit asks for it. SSO and proxy accounts keep
    their password with the provider, and the shared demo login is exempt."""
    if user is None or getattr(user, "auth_source", None) != "local" or user.email:
        return False
    if getattr(user, "managed_account", False):      # its managers can help (D-286)
        return False
    from app import demo
    return not (demo.enabled() and user.username == settings.demo_username.strip())


def set_user_email(session, user: User, email: str | None, *, actor: User | None,
                   proven: bool) -> str | None:
    """Set (or clear, with an empty value) a user's email. Returns an error
    message instead of saving when it's malformed or already taken. A local
    account can change its address but not remove it (D-220).

    Resets and setup links go to this address, so a change is written down and
    the OLD address is told (SPEC-17 §3.1, D-287). `proven`: more than the
    password shows it was the person, or the operator did it."""
    email = (email or "").strip() or None
    if email is None and user.auth_source == "local":
        return "Your account needs an email address for password resets: change it, don't remove it."
    if email is not None:
        if (problem := email_problem(email)) is not None:
            return problem
        if email_in_use(session, email, exclude_id=user.id):
            return "That email is already used by another account."
    old = user.email
    if email == old:
        return None
    user.email = email
    user.email_unproven_at = None if proven else _now()
    session.add(AccountEvent(user_id=user.id, actor_id=actor.id if actor else None,
                             action="email_changed", detail=mask_email(email)))
    session.commit()
    if old:
        tell_old_address(old, user)
    return None


def who_helps(user: User) -> str:
    """Whom this person asks when something is wrong with their sign-in: a managed account's
    managers, and not an admin (SPEC-16 §4.1)."""
    from sqlalchemy.orm import object_session

    from app import scope
    session = object_session(user)
    managed = (scope.looked_after(session, user)[0] if session is not None
               else user.managed_account)
    return "a manager of your household" if managed else "whoever runs your server"


def tell_old_address(old: str, user: User) -> None:
    from app.email import send_email
    send_email(old, "Your Run·dere email address was changed",
               f"The email address of the account {user.username} was "
               f"{'changed' if user.email else 'removed'}. Password resets no longer come to "
               "this address.\n\nIf this wasn't you, someone may know your password. Tell "
               f"{who_helps(user)} now: they can put it right and sign everyone out of the "
               "account.")


def must_choose_password(user: User) -> bool:
    """Someone else chose this password, so its owner chooses their own before
    anything opens (SPEC-17 §4.2). Only where it is what signs them in."""
    return user.password_chosen_by == "other" and user.auth_source == "local"


def mask_email(email: str | None) -> str | None:
    """`m…@e….test`: enough to recognise your own, not enough to learn one."""
    name, _, host = (email or "").partition("@")
    first, _, rest = host.rpartition(".")
    return f"{name[:1]}…@{first[:1]}….{rest}" if host else None


def set_own_password(session, user: User, password: str, action: str = "password_changed", *,
                     tell: str | None = "") -> None:
    """The person chose a new password. Nobody else knows it now (D-211), and
    every session ends. Commits, and tells them: at `tell`, when their address changes
    with it."""
    to = user.email if tell == "" else tell
    if not verify_password(password, user.password_hash):
        user.password_chosen_by = None        # the same one again is still known
    user.password_hash = hash_password(password)
    end_sessions(session, user)
    session.add(AccountEvent(user_id=user.id, actor_id=user.id, action=action))
    session.commit()
    if to:
        from app.email import send_email
        send_email(to, "Your Run·dere password was changed",
                   f"The password of the account {user.username} was changed, and every device "
                   "was signed out.\n\nIf this wasn't you, reset it from the sign-in page and "
                   f"tell {who_helps(user)}.")


class NotLinkable(ValueError):
    """An admin can't link an account to this traveller. Says why."""


class InHousehold(NotLinkable):
    """A person without a login in a household: only its managers link an account
    to them (SPEC-16 §6). Says what it says of a traveller who isn't there, because
    who is in a household isn't an admin's to know. The same for a name that came
    with somebody's linked trip (SPEC-14 §6.1), which nobody can link."""
    def __init__(self):
        super().__init__("That traveller can't be linked here.")


class PlaceholderGuest(NotLinkable):
    """The traveller is a trip's placeholder guest (D-100). D-249: promote them
    on Manage travellers first; an account never links to one."""
    def __init__(self, name: str):
        self.name = name
        super().__init__(
            f"{name} is a placeholder guest added from a trip. Untick Placeholder "
            "guest for them under Manage travellers, then link the account here.")


class TravellerTaken(ValueError):
    """The traveller already has an account (D-117), or is gone."""


def _claim_traveller(session, traveler_id: int, user_id: str | None = None,
                     household_id: str | None = None) -> None:
    """Hold this traveller for an account until the caller commits, or raise
    TravellerTaken. Accounts and travellers are one to one (D-117, D-250). The
    write comes first and the look after it: a second link waits for the first
    to commit (Postgres on the row, SQLite on its one writer), then sees it.

    `household_id`: the household whose manager is linking. Anyone else gets
    InHousehold for a person in one, brought in this moment included (SPEC-16 §6)."""
    if not session.query(TravelerIdentity).filter(TravelerIdentity.id == traveler_id).update(
            {"kind": TravelerIdentity.kind}, synchronize_session=False):
        raise TravellerTaken("That traveller no longer exists.")
    home, link = session.query(TravelerIdentity.household_id, TravelerIdentity.link_id).filter(
        TravelerIdentity.id == traveler_id).one()
    if home != household_id or link is not None:       # or a linked trip's (SPEC-14 §6.1)
        raise InHousehold
    q = session.query(User.username).filter(User.traveler_id == traveler_id)
    if user_id is not None:
        q = q.filter(User.id != user_id)
    other = q.first()
    if other is not None:
        name = session.get(TravelerIdentity, traveler_id).display_name
        raise TravellerTaken(f"{name} is already linked to {other[0]}. Unlink them first.")


def link_traveller(session, user: User, traveler_id: int | None, *,
                   only_unlinked: bool = False, household_id: str | None = None) -> None:
    """Make an existing account this traveller, or nobody (None): the one way to
    do it (create_user is the other, for a new account). Raises TravellerTaken
    when another account has the traveller, and with `only_unlinked` when this
    account got one meanwhile; then roll back. Linking it to the traveller it
    already has changes nothing, so a pair from before 5.3 stays. Raises InHousehold
    for a person in a household, unless `household_id` says its manager is asking.
    Caller commits."""
    from app.trips import who
    # The account first, then the traveller: the purge takes them in that order.
    session.query(User.id).filter(User.id == user.id).with_for_update().all()
    session.refresh(user, ["traveler_id"])
    if traveler_id != user.traveler_id:
        # The one they leave as well (D-294): a save of their own on its way there
        # comes before this or finds itself unlinked (acting.hold_own). By id, as
        # the purge takes them.
        for t in sorted(t for t in (traveler_id, user.traveler_id) if t is not None):
            session.query(TravelerIdentity).filter(TravelerIdentity.id == t).update(
                {"kind": TravelerIdentity.kind}, synchronize_session=False)
    if traveler_id is not None and traveler_id != user.traveler_id:
        _claim_traveller(session, traveler_id, user.id, household_id)
        session.refresh(user, ["traveler_id"])          # SQLite: now the only writer
    before = user.traveler_id
    if only_unlinked and before is not None:
        raise TravellerTaken("This account is already linked to a traveller.")
    user.traveler_id = traveler_id
    who.relinked(session, user.id, before, traveler_id)                    # D-289


def resolve_traveler(session, *, traveler_id: str | int | None,
                     new_name: str | None, kind: str = "guest",
                     reuse_existing: bool = False) -> int | None:
    """Onboarding traveller link (D-117: pick existing OR create new). A non-empty
    `new_name` mints a TravelerIdentity; else an existing id is used as given.

    Names are unique, so a typed name that's already on the roster (any case)
    can't be minted again. The admin and first-run callers pass
    `reuse_existing=True` and get that traveller back: typing the name is the
    same as picking it. Self-service never does (D-204: linking to an existing
    traveller is admin-only), so there it's a ValueError; those callers refuse
    the name first with a message (`_claim_problem`).

    A placeholder guest (D-100) is never linked, by name or by id: it raises
    PlaceholderGuest. D-249: an admin promotes them on Manage travellers
    (untick Placeholder guest), then links the account on the Users page.

    Nor is a household's person without a login (SPEC-16 §6): by id it raises
    InHousehold, and their name counts as free, whoever types it."""
    if new_name and new_name.strip():
        name = new_name.strip()
        from app import scope
        same = session.query(TravelerIdentity).filter(
            scope.own_people(), func.lower(TravelerIdentity.display_name) == name.lower(),
            TravelerIdentity.household_id.is_(None))
        existing = same.order_by(TravelerIdentity.id).first()
        if existing is not None:
            if not reuse_existing:
                raise ValueError("a traveller with that name already exists")
            if existing.generic:
                raise PlaceholderGuest(existing.display_name)
            return existing.id
        traveler = TravelerIdentity(display_name=name, kind=kind)
        session.add(traveler)
        session.commit()
        session.refresh(traveler)
        return traveler.id
    if traveler_id in (None, "", "none"):
        return None
    picked = session.get(TravelerIdentity, int(traveler_id))
    # One answer for all three. link_id: a name on somebody's linked trip (SPEC-14 §6.1).
    if picked is None or picked.household_id is not None or picked.link_id is not None:
        raise InHousehold
    if picked is not None and picked.generic:
        raise PlaceholderGuest(picked.display_name)
    return int(traveler_id)


def create_reset_token(session, user: User) -> str:
    opaque = "yrst_" + secrets.token_hex(32)
    session.add(PasswordResetToken(
        user_id=user.id, token_hash=_hash_opaque(opaque),
        expires_at=_now() + timedelta(seconds=settings.password_reset_ttl_seconds)))
    session.commit()
    return opaque


def peek_reset_token(session, opaque: str) -> User | None:
    """Validate a reset token WITHOUT consuming it (for rendering the reset form)."""
    row = session.query(PasswordResetToken).filter_by(token_hash=_hash_opaque(opaque)).one_or_none()
    if row is None or row.used_at is not None or _now() > _as_aware(row.expires_at):
        return None
    user = session.get(User, row.user_id)
    # Moved to SSO since the link was sent: there is no password to reset (D-287).
    return user if user is not None and user.auth_source == "local" else None


def consume_reset_token(session, opaque: str, new_password: str) -> User | None:
    """Validate + spend the token, set the new password, and sign the user out
    everywhere (token_version bump). Returns the user or None if invalid."""
    row = session.query(PasswordResetToken).filter_by(token_hash=_hash_opaque(opaque)).one_or_none()
    if row is None or row.used_at is not None or _now() > _as_aware(row.expires_at):
        return None
    user = session.get(User, row.user_id)
    if user is None or user.auth_source != "local":
        return None
    row.used_at = _now()
    set_own_password(session, user, new_password, "password_reset")
    return user
