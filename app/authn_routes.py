"""Auth routes (Yonder 4.0 Phase 1a — SPEC-4 Workstream B).

Two faces, one identity model:
- **Web** (server-rendered): GET/POST ``/login`` and POST ``/logout`` set/clear
  an httpOnly JWT session cookie (D-113 web-session choice).
- **Mobile / API**: ``/api/v1/auth/*`` issues a short access JWT + a rotating
  refresh token, and exposes ``/me``. This is the uniform token flow the iOS app
  and MCP will use.

OIDC endpoints arrive in Phase 1b behind the same router.
"""
from __future__ import annotations

from pathlib import Path
from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app import authn, confirm
from app.api_v1 import Instant  # D-224: instants carry their offset
from app.auth import RateLimiter, client_ip
from app.config import settings
from app.db import get_session
from app.models import User

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "review" / "templates"))
from app.icons import install as _install_icons  # noqa: E402
_install_icons(templates)


def _safe_next(nxt: str | None) -> str:
    """Only allow local absolute paths — never an off-site open redirect.
    Browsers read a backslash as a slash, so "/\\evil.example" is off-site too,
    and control characters can split the Location header (YONDER-293)."""
    if (nxt and nxt.startswith("/") and not nxt.startswith("//")
            and "\\" not in nxt and not any(ord(c) < 32 or ord(c) == 127 for c in nxt)):
        return nxt
    return "/"


# Failed password sign-ins, per client address and per username (YONDER-293).
# In-process like the other limiters: one app process per server.
_login_by_ip = RateLimiter(settings.login_rate_limit, settings.login_rate_window_seconds)
_login_by_user = RateLimiter(settings.login_rate_limit, settings.login_rate_window_seconds)


def login_throttled(request: Request, username: str) -> bool:
    return (_login_by_ip.blocked(client_ip(request))
            or _login_by_user.blocked((username or "").strip().lower()))


def login_failed(request: Request, username: str) -> None:
    _login_by_ip.record(client_ip(request))
    _login_by_user.record((username or "").strip().lower())


_TOO_MANY = "Too many sign-in attempts. Try again in a few minutes."


class UserOut(BaseModel):
    """The user payload (the API contract the app decodes — YONDER-58)."""
    id: str
    username: str
    is_admin: bool
    auth_source: str
    traveler_id: int | None = None
    email: str | None = None
    share_with_admins: bool = False        # private by default (D-220)
    sharing_prompt: bool = False
    opt_out_blocker: str = ""              # always "" since D-220; kept for the app
    reset_note: str = ""                   # what a forgotten password means here (D-220)
    email_required: bool = False           # a local account must add an email first (D-220)
    support_until: Instant = None  # when support access ends; null = until turned off (D-211)
    # From the person's own travel profile — theirs alone, so only on their own
    # payload: the currency an expense defaults to (YONDER-213) and the zone
    # their "now" runs on (D-187).
    base_currency: str | None = None
    timezone: str | None = None
    # Appearance (SPEC-8 §15). The theme is per account (D-237): the stored id,
    # the theme to draw (D-240: the server resolves; unknown ids fall back to
    # base) and whether the scenery floor shows (D-239). Own payload only.
    ui_theme: str = "base"
    resolved_theme: str = "base"
    scenery: bool = True
    # D-257: how often Surprise me (ui_theme "random") moves on: day | week.
    theme_every: str = "day"
    # D-259: with ui_theme "next-trip", the theme (or "random") drawn when no
    # trip decides. None = the server's default.
    theme_fallback: str | None = None
    # D-253 (SPEC-8 §16.3): where a drop onto an empty timeline day lands,
    # HH:MM; 08:00 until the person sets their own.
    day_start_time: str = "08:00"


class TokenOut(BaseModel):
    access: str
    refresh: str
    token_type: str = "bearer"
    expires_in: int
    user: UserOut


def _support_until(u: User):
    """A live grant's end time, or None (off, or until turned off)."""
    from app import scope, support
    return support.until(u) if scope.support_live(u) else None


def _user_public(u: User) -> dict:
    """The user payload of /me and every token response. The sharing fields
    (YONDER-101, SPEC-4.2 §3.3) let the app ask the first-sign-in sharing
    question and show the Settings toggle with the web's exact rules."""
    from app.accounts_routes import opt_out_blocker, reset_note
    base_currency = tz = None
    if u.traveler_id is not None:
        from app.db import SessionLocal
        from app.models import TravelerIdentity
        from app.trips import who
        with SessionLocal() as s:
            mine = who.details(s.get(TravelerIdentity, u.traveler_id), u.id)     # D-294
            base_currency, tz = mine.base_currency, mine.timezone
    return {"base_currency": base_currency, "timezone": tz,
            "id": u.id, "username": u.username, "is_admin": bool(u.is_admin),
            "auth_source": u.auth_source, "traveler_id": u.traveler_id,
            "email": u.email, "share_with_admins": bool(u.share_with_admins),
            "sharing_prompt": bool(u.sharing_prompt),
            # Always "" since D-220 (going private never waits on an email); kept
            # for the app, which reads it.
            "opt_out_blocker": opt_out_blocker(u),
            # The same note the web shows a private local account without a
            # reachable email: only the server's operator could reset its password.
            "reset_note": reset_note(u),
            # The web asks for it at every visit; the app should too (SPEC-4.2 §3.3).
            "email_required": authn.needs_email(u),
            "support_until": _support_until(u),
            **_appearance(u)}


def _appearance(u: User) -> dict:
    """The person's theme fields (D-237, D-239, D-240, D-257): what they chose
    (a package id or a mode such as "random") and what to draw today."""
    from app import themes
    stored = getattr(u, "ui_theme", None) or themes.BASE
    scenery = getattr(u, "scenery", None)
    return {"ui_theme": stored, "resolved_theme": themes.for_account(u),
            "scenery": True if scenery is None else bool(scenery),
            "theme_every": getattr(u, "theme_every", None) or "day",
            "theme_fallback": getattr(u, "theme_fallback", None),
            # Not appearance, but the same own-payload setting (D-253).
            "day_start_time": getattr(u, "day_start_time", None) or "08:00"}


# --------------------------------------------------------------------------- web
@router.get("/login", response_class=HTMLResponse)
def login_form(request: Request, next: str = "/", error: str | None = None,
               msg: str | None = None, session: Session = Depends(get_session)):
    if authn.resolve_user(session, request) is not None:
        return RedirectResponse(_safe_next(next), status_code=303)
    from app import oidc
    if settings.auth_proxy_header_trust:
        # The trusted proxy says who this is, but not that a second step was
        # used, and one is needed (D-287): its header is the first step.
        user = authn.proxy_account(session, request)
        if user is not None:
            from app.second_step_routes import sign_in
            return sign_in(request, session, user, next)
        if not error and authn.proxy_name_in_use(session, request):
            error = authn.NAME_IN_USE
    forced = oidc.forced_on(request)
    # SSO-only host (YONDER-164): straight to the IdP. After a failed attempt
    # (error set) show the page instead, with just a retry, so it can't loop.
    # Not on the way to joining a trip: the invitation is after the "#", which a browser
    # carries through every redirect to the identity provider. The page keeps it in this tab
    # (static/login_keep.js) and the button starts a clean address (SPEC-14 §3).
    if forced and not error and _safe_next(next) != "/trips/join":
        return RedirectResponse(f"/oidc/login?next={quote(_safe_next(next), safe='')}",
                                status_code=303)
    return templates.TemplateResponse(request, "login.html",
                                      {"next": _safe_next(next), "error": error,
                                       "msg": msg, **_login_options(request)})


def _login_options(request: Request) -> dict:
    from app import demo, oidc
    from app.config import settings
    forced = oidc.forced_on(request)
    if demo.enabled():
        # D-198: the shared login is shown on the page; it isn't a secret.
        return {"password_allowed": True, "registration_open": False,
                "oidc_enabled": False, "oidc_name": "",
                "demo": {"username": settings.demo_username.strip(),
                         "password": settings.demo_password}}
    return {"password_allowed": not forced,
            "registration_open": settings.auth_registration_open and not forced,
            "oidc_enabled": oidc.offered_on(request),
            "oidc_name": settings.oidc_display_name}


@router.post("/login")
def login_submit(request: Request, username: str = Form(...), password: str = Form(...),
                 next: str = Form("/"), session: Session = Depends(get_session)):
    from app import oidc
    if oidc.forced_on(request):
        return RedirectResponse(f"/oidc/login?next={quote(_safe_next(next), safe='')}",
                                status_code=303)
    if login_throttled(request, username):
        return templates.TemplateResponse(
            request, "login.html",
            {"next": _safe_next(next), "error": _TOO_MANY,
             "username": username, **_login_options(request)}, status_code=429)
    try:
        user = authn.authenticate_local(session, username, password, say_off=True)
    except authn.TurnedOff:
        return templates.TemplateResponse(
            request, "login.html",
            {"next": _safe_next(next), "error": "A manager of your household turned this account off. "
             "Ask them to turn it on.", "username": username, **_login_options(request)},
            status_code=403)
    if user is None:
        login_failed(request, username)
        return templates.TemplateResponse(
            request, "login.html",
            {"next": _safe_next(next), "error": "Incorrect username or password.",
             "username": username, **_login_options(request)}, status_code=401)
    from app.second_step_routes import sign_in
    return sign_in(request, session, user, next)


@router.post("/logout")
def logout(request: Request):
    # The session ends on the server too, not just in this browser, and the
    # fresh confirmation goes with it (SPEC-13 §4.1).
    authn.sign_out_web_token(request.cookies.get(settings.auth_cookie_name))
    resp = RedirectResponse("/login", status_code=303)
    authn.clear_session_cookie(resp)
    confirm.clear(resp)
    from app import second_step
    second_step.clear_cookies(resp)
    return resp


# --------------------------------------------------------------------------- mobile / API
class LoginBody(BaseModel):
    username: str
    password: str


class RefreshBody(BaseModel):
    refresh: str


class SignInRefused(BaseModel):
    """Why the API issued no tokens. `deletion_pending` is true when the account
    is locked, waiting to be deleted (D-242): the app says so and links to
    `<server>/account/delete`, where the person can cancel or export."""
    detail: str
    deletion_pending: bool = False
    # D-287: a second step is needed, so a password alone gets no tokens. The app
    # signs in through the browser instead.
    mfa_required: bool = False
    # SPEC-17 §4.2: with `mfa_required`, which sends apps that don't know this one to the
    # browser too. It isn't about a second step: they have to choose their own password.
    choose_password: bool = False


def _deletion_pending_response() -> JSONResponse:
    from app import oauth
    return JSONResponse({"detail": oauth.DELETION_PENDING, "deletion_pending": True},
                        status_code=403)


def _mfa_required_response(status: int = 403) -> JSONResponse:
    from app import oauth
    return JSONResponse({"detail": oauth.MFA_REQUIRED, "mfa_required": True}, status_code=status)


_REFUSED = {403: {"model": SignInRefused,
                  "description": "No tokens: password sign-in is off on this address, "
                                 "the account is waiting to be deleted "
                                 "(`deletion_pending`), or a second step is needed, "
                                 "or a password of their own, chosen in the browser "
                                 "(`mfa_required`, and then `choose_password` too)."}}


class AuthMethodsOut(BaseModel):
    """How someone may sign in on the host this was asked on (YONDER-180)."""
    password: bool                 # POST /api/v1/auth/login is accepted here
    oauth: bool                    # /oauth/authorize (the server's own OAuth, YONDER-107)
    # The built-in app client to use with it (D-194); None = this server can't
    # sign the app in with OAuth (older server, or no app redirect configured).
    oauth_client_id: str | None = None
    # Each platform's built-in client (D-223): {"ios": …, "android": …}, None
    # where it isn't usable. oauth_client_id stays the iOS alias for shipped builds.
    oauth_clients: dict[str, str | None] = {}
    sso: bool                      # "Sign in with <sso_name>" is offered here
    sso_name: str | None = None
    sso_forced: bool = False       # SSO is the only way in on the web here
    registration_open: bool = False
    # D-287: everyone here needs a second step, so `password` is false and the
    # app signs in through the browser (`oauth`).
    mfa_required: bool = False
    server_name: str = "Run·dere"
    # D-198: a read-only demo server. The app shows its banner and hides edit
    # controls (every trip also reports can_edit=false).
    demo: bool = False
    version: str
    # D-244: what this server can do, by stable name (app/capabilities.py). An
    # app gates a feature on a name, not on the version or a 404.
    capabilities: list[str] = []


@router.get("/api/v1/auth/methods", response_model=AuthMethodsOut)
def api_auth_methods(request: Request):
    """The sign-in choices for THIS host, unauthenticated, for the app's login
    screen (YONDER-180): the same per-host rules as the web login
    (_login_options, YONDER-164). The host is the one the request was made to —
    never a forwarded or proxy-supplied identity header. An older server
    answers 404, which the app reads as "password only"."""
    from app import capabilities, demo, oauth, oidc, second_step
    from app.config import settings
    from app.db import SessionLocal
    if demo.enabled():
        # Plain username and password only: no OAuth, SSO or registration.
        return {"password": True, "oauth": False, "oauth_client_id": None,
                "oauth_clients": dict.fromkeys(oauth.APP_CLIENT_PLATFORMS), "sso": False,
                "sso_name": None, "sso_forced": False, "registration_open": False,
                "demo": True, "version": settings.app_version,
                "capabilities": capabilities.current()}
    forced = oidc.forced_on(request)
    sso = oidc.offered_on(request)
    with SessionLocal() as session:
        clients = {platform: cid if oauth.app_client_ready(session, cid) else None
                   for platform, cid in oauth.APP_CLIENT_PLATFORMS.items()}
        mfa = second_step.required(session)
    return {"password": not (settings.oidc_force_api_login and forced) and not mfa,
            "mfa_required": mfa,
            "oauth": True,
            "oauth_client_id": clients["ios"],
            "oauth_clients": clients,
            "sso": sso,
            "sso_name": settings.oidc_display_name if sso else None,
            "sso_forced": forced,
            "registration_open": settings.auth_registration_open and not forced,
            "version": settings.app_version,
            "capabilities": capabilities.current()}


@router.post("/api/v1/auth/login", response_model=TokenOut, responses=_REFUSED)
def api_login(body: LoginBody, request: Request, session: Session = Depends(get_session)):
    from app import oidc, second_step
    from app.config import settings
    if settings.oidc_force_api_login and oidc.forced_on(request):
        return JSONResponse({"detail": "password sign-in is disabled on this address; "
                                       "use single sign-on"}, status_code=403)
    if second_step.required(session):
        return _mfa_required_response()
    if login_throttled(request, body.username):
        return JSONResponse({"detail": _TOO_MANY}, status_code=429)
    try:
        user = authn.authenticate_local(session, body.username, body.password, say_off=True)
    except authn.TurnedOff:
        return JSONResponse({"detail": "a manager of your household turned this account off"},
                            status_code=403)
    if user is None:
        login_failed(request, body.username)
        return JSONResponse({"detail": "invalid credentials"}, status_code=401)
    if authn.deletion_pending(user):
        # D-242: said only once the password has been verified, so it tells a
        # stranger nothing about which accounts are pending.
        return _deletion_pending_response()
    if not second_step.passes(session, user, False):
        # Their own second step (D-287), said only once the password was right.
        return _mfa_required_response()
    if authn.must_choose_password(user):
        # SPEC-17 §4.2. The same flag, because the way on is the same: the browser.
        return JSONResponse({"detail": "choose your own password first: sign in on the web",
                             "mfa_required": True, "choose_password": True}, status_code=403)
    from datetime import datetime, timezone
    user.last_login_at = datetime.now(timezone.utc)
    session.commit()
    refresh = authn.create_refresh_token(session, user, request.headers.get("user-agent"),
                                         mfa=False)
    return {"access": authn.issue_access_token(user, mfa=False), "refresh": refresh,
            "token_type": "bearer", "expires_in": _access_ttl(), "user": _user_public(user)}


@router.post("/api/v1/auth/refresh", response_model=TokenOut, responses=_REFUSED)
def api_refresh(body: RefreshBody, request: Request, session: Session = Depends(get_session)):
    user = authn.consume_refresh_token(session, body.refresh)   # validates + rotates
    if user is None:
        if authn.refresh_owner_pending(session, body.refresh):
            # D-242: the holder of a refresh token of a locked account learns why
            # it stopped working. Still no tokens.
            return _deletion_pending_response()
        if authn.refresh_needs_second_step(session, body.refresh):
            return _mfa_required_response(401)
        return JSONResponse({"detail": "invalid or expired refresh token"}, status_code=401)
    passed = user.passed_second_step                 # copied, never upgraded (D-287)
    refresh = authn.create_refresh_token(session, user, request.headers.get("user-agent"),
                                         mfa=passed)
    return {"access": authn.issue_access_token(user, mfa=passed), "refresh": refresh,
            "token_type": "bearer", "expires_in": _access_ttl(), "user": _user_public(user)}


@router.post("/api/v1/auth/logout")
def api_logout(body: RefreshBody, session: Session = Depends(get_session)):
    authn.revoke_refresh_token(session, body.refresh)
    return JSONResponse(status_code=204, content=None)


@router.get("/api/v1/auth/me", response_model=UserOut)
def api_me(user: User = Depends(authn.current_user)):
    return _user_public(user)


class AppearanceBody(BaseModel):
    """Both optional: send only what changes."""
    ui_theme: str | None = Field(None, max_length=32, description=(
        "A theme id from GET /api/v1/themes (e.g. base, desert), \"random\" for "
        "Surprise me (D-257, capability theme_surprise) or \"next-trip\" for Match "
        "my next trip (D-259, capability theme_next_trip). Unknown ids are rejected "
        "with 422."))
    scenery: bool | None = Field(None, description="Show the scenery floor (D-239).")
    theme_every: Literal["day", "week"] | None = Field(None, description=(
        "How often Surprise me moves on (D-257)."))
    theme_fallback: str | None = Field(None, max_length=32, description=(
        "With Match my next trip: the theme id, or \"random\", drawn when no trip "
        "decides (D-259). \"\" clears it, so the server's default applies."))
    day_start_time: str | None = Field(None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$|^$",
                                       description=(
        "HH:MM: where a timeline drop onto an empty day lands (D-253). \"\" "
        "goes back to 08:00."))


@router.patch("/api/v1/auth/me", response_model=UserOut)
def api_set_appearance(body: AppearanceBody, user: User = Depends(authn.first_party_user),
                       session: Session = Depends(get_session)):
    """Set your own theme and scenery switch (SPEC-8 §15, D-237, D-239). The
    theme is checked against the manifest, never a fixed list, so a new theme
    package is selectable without a release (D-240). Only ever the caller's own
    row: there is no user id to name. An admin's default applies only to new
    accounts (D-258). First-party only,
    like the sharing and email setters: the theme shows on the person's own
    surfaces (the web and the apps), so only those change it, never a
    connected app or an API token, which may still read it."""
    from app import themes
    user = session.get(User, user.id)
    if body.ui_theme is not None:
        if not themes.is_choice(body.ui_theme):
            return JSONResponse({"detail": f"unknown theme {body.ui_theme!r}; see "
                                 "GET /api/v1/themes, \"random\" or \"next-trip\""},
                            status_code=422)
        user.ui_theme = body.ui_theme
    if body.theme_every is not None:
        user.theme_every = body.theme_every
    if body.theme_fallback is not None:
        if body.theme_fallback and not themes.is_fallback(body.theme_fallback):
            return JSONResponse({"detail": f"theme_fallback: unknown theme "
                                 f"{body.theme_fallback!r}"}, status_code=422)
        user.theme_fallback = body.theme_fallback or None
    if body.scenery is not None:
        user.scenery = body.scenery
    if body.day_start_time is not None:
        user.day_start_time = body.day_start_time or None
    session.commit()
    session.refresh(user)
    return _user_public(user)


class SharingBody(BaseModel):
    share: bool
    duration: str = "standing"             # 24h | 7d | standing (D-211)


class EmailBody(BaseModel):
    email: str = ""                     # empty clears it
    current_password: str = ""          # required for local accounts
    code: str = ""                      # required when you have a second step (D-287)


@router.put("/api/v1/auth/me/sharing", response_model=UserOut)
def api_set_sharing(body: SharingBody, user: User = Depends(authn.first_party_user),
                    session: Session = Depends(get_session)):
    """Turn support access on (for `duration`: 24h, 7d or standing) or off, as on
    the web (D-211). Audited, and clears the first-sign-in question. First-party
    only (the app or the web), never a connected app."""
    from app.accounts_routes import _set_sharing
    user = session.get(User, user.id)
    error = _set_sharing(session, user, body.share, body.duration)
    if error:
        return JSONResponse({"detail": error}, status_code=400)
    session.refresh(user)
    return _user_public(user)


@router.put("/api/v1/auth/me/email", response_model=UserOut)
def api_set_email(body: EmailBody, request: Request, user: User = Depends(authn.first_party_user),
                  session: Session = Depends(get_session)):
    """Set, change or clear your email — where password-reset links go. As on
    the web (/account/email): a local account must give its current password
    (a hijacked session must not be able to redirect resets). First-party only.
    Removing it is allowed (D-220); `reset_note` then says what that means."""
    from app import second_step
    proven = second_step.proven_session(session, user, user.passed_second_step)
    user = session.get(User, user.id)
    problem = second_step.reauthenticate(request, session, user, body.current_password, body.code)
    if problem:
        # "current password is incorrect", or with a second step on, one answer
        # for either being wrong (D-287).
        return JSONResponse({"detail": problem[0].lower() + problem[1:]},
                            status_code=429 if problem == second_step.TOO_MANY else 403)
    error = authn.set_user_email(session, user, body.email, actor=user, proven=proven)
    if error:
        status = 409 if "already used" in error else 400
        return JSONResponse({"detail": error}, status_code=status)
    session.refresh(user)
    return _user_public(user)


def _access_ttl() -> int:
    from app.config import settings
    return settings.jwt_access_ttl_seconds
