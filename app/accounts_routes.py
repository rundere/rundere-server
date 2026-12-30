"""Account onboarding & management (Yonder 4.0 Phase 1a.1 — SPEC-4 D-117).

- **/setup**   first-run: create the initial admin while the users table is
               empty (always reachable then; 404s once any user exists).
- **/register** self-service sign-up, only when TX_AUTH_REGISTRATION_OPEN.
- **/forgot**, **/reset/{token}** — password reset via a one-time link (emailed
  when SMTP is configured; otherwise an admin hands over the link).
- **/account** your own account: change your password, and set/change the
               email that reset links go to (both need your current password);
               choose whether to share your data with admins (4.1).
- **/account** also lists Connected apps (OAuth grants, YONDER-107) with
               revoke, and personal API tokens (create / show once / revoke).
- **/account/sharing** that choice; self-registered / SSO users are asked it
               at first sign-in, together with which traveller they are when
               the account has none (YONDER-145).
- **/account/traveller** an unlinked account adds itself as a NEW traveller;
               linking to an existing one is the admin's (D-204).
- **/users**   Administer → Users: admin creates accounts, sets/【resets】
               passwords, toggles admin/active, and links a Traveller
               (pick existing OR create new).

Every account maps to a TravelerIdentity (the self/guest roster) — one identity
per person, which Phase 2 trip-sharing builds on.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote_plus

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

from app import account_deletion as deletion
from app import authn, household_sharing, households, managed_accounts, scope
from app.auth import RateLimiter, client_ip
from app.config import settings
from app.confirm import web_user
from app.db import get_session
from app.email import deliver, email_configured, send_email, smtp_summary
from app.models import AccountEvent, AccountMark, HouseholdMember, TravelerIdentity, User

log = logging.getLogger("rundere.accounts")
router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "review" / "templates"))
from app.icons import install as _install_icons  # noqa: E402
_install_icons(templates)


def _now():
    return datetime.now(timezone.utc)


def _travelers(session: Session) -> list[TravelerIdentity]:
    """The de-duplicated traveller roster surfaced to the admin for user↔traveller
    linking (D-124) — the ONLY user-entered item an admin sees in the UI. Names
    are already unique in the schema; generic placeholder guests (roster stand-ins,
    not real people) are excluded from selection until promoted on Manage
    travellers (D-249)."""
    return (session.query(TravelerIdentity)
            .filter(TravelerIdentity.generic.is_(False), scope.own_people(),
                    TravelerIdentity.household_id.is_(None))     # its managers' (SPEC-16 §6)
            .order_by(TravelerIdentity.display_name).all())


_ASK_ADMIN = ("To be linked to a traveller who's already on trips, ask an admin "
              "(Administer → Users).")


def _named_traveler(session: Session, name: str,
                    user: User | None = None) -> TravelerIdentity | None:
    """The traveller with this name, any case, or None. Someone who has joined a
    household means the person in it. To anyone else a household's people don't
    exist: the name counts as free (SPEC-16 §6)."""
    name = (name or "").strip()
    if not name:
        return None
    same = session.query(TravelerIdentity).filter(
        scope.own_people(),
        func.lower(TravelerIdentity.display_name) == name.lower()).order_by(TravelerIdentity.id)
    home = scope.household_of(session, user)
    ours = same.filter(TravelerIdentity.household_id == home.household_id).first() if home else None
    return ours or same.filter(TravelerIdentity.household_id.is_(None)).first()


def _claim_problem(session: Session, traveler_id: str, new_name: str) -> str:
    """Why this self-service claim isn't allowed, or "". D-204: self-service only
    ever ADDS a new traveller. Picking an existing one (YONDER-145 allowed any
    unclaimed one) handed over every trip that traveller is on, so linking to an
    existing traveller is an admin action. `traveler_id` is refused outright.
    A name that's already taken isn't an error any more (D-250): the person is
    asked whether that's them, and can ask an admin to link them."""
    if traveler_id not in ("", "none", None):
        return _ASK_ADMIN
    return ""


def _claim_traveler(session: Session, user: User, traveler_id: str,
                    new_name: str) -> tuple[str, str | None]:
    """Link an unlinked user to a NEW traveller named `new_name` (D-204).
    Leaving it empty skips it. Returns (error message or "", the typed name
    when it's already a traveller's). D-250: an existing name links nothing; the
    caller asks the person whether it's them (`_ask_page`)."""
    new_name = (new_name or "").strip()
    if user.traveler_id is not None or (not new_name and traveler_id in ("", "none")):
        return "", None
    if (problem := _claim_problem(session, traveler_id, new_name)):
        return problem, None
    if (taken := _named_traveler(session, new_name, user)) is not None:
        return "", taken.display_name
    tid = authn.resolve_traveler(session, traveler_id=None, new_name=new_name)
    try:
        authn.link_traveller(session, user, tid, only_unlinked=True)
    except authn.TravellerTaken:            # an admin linked one of the two meanwhile
        session.rollback()
        session.refresh(user)
        return "", None if user.traveler_id is not None else new_name
    session.commit()
    return "", None


def _ask_page(request: Request, name: str, nxt: str):
    """D-250: "There's already a <name> on trips here. Is that you?" The person
    can ask an admin to link them, pick another name, or skip; either way they
    carry on. The name stays in the form, never in a URL."""
    return templates.TemplateResponse(request, "traveller.html", {
        "next": _safe_next(nxt), "travelers": [], "ask": name})


# How often one account, and one address, may name a household's manager.
_ask_limiter = RateLimiter(settings.login_rate_limit, settings.login_rate_window_seconds)
_ASK_LATER = "That's too many tries. Wait a while, then ask again."
_ASK_NAME = "Type your name too, as it is in their household."


def _ask_manager(request: Request, session: Session, user: User, name: str, manager: str | None,
                 nxt: str):
    """The answer for an account that says who plans its trips (SPEC-16 §6). The
    same page, log and wait whether or not the username and the name are right.
    `manager` None: the account is in a household, and means the person there."""
    keys = ([f"account:{user.id}", f"ip:{client_ip(request)}"]
            if manager is not None else [f"account:{user.id}"])
    problem = (_ASK_NAME if not name.strip()
               else _ASK_LATER if not all([_ask_limiter.allow(k) for k in keys]) else "")
    if problem:
        return RedirectResponse(f"/account/traveller?next={quote_plus(_safe_next(nxt))}"
                                f"&err={quote_plus(problem)}", status_code=303)
    username = user.username
    emails = households.ask_managers(session, user, name, manager)
    session.commit()
    # Sent after the answer: waiting for the mail server would tell a right name.
    return templates.TemplateResponse(
        request, "traveller.html",
        {"next": _safe_next(nxt), "travelers": [], "asked": True, "just_asked": True},
        background=BackgroundTask(_mail_managers, emails, username))


def _mail_managers(emails: list[str], username: str) -> None:
    """Only the username goes out (D-197); the page shows which person."""
    base = (settings.public_base_url or "").rstrip("/")
    page = f"{base}/settings/household" if base else "Settings → Household"
    for email in emails:
        send_email(email, "Run·dere: is this someone in your household?",
                   f"{username} has an account now and says they are someone in your "
                   f"household. Link them or say no on {page}.")


def _notify_link_request(session: Session, user: User) -> None:
    """Tell the admins that someone asks to be linked (D-250). Only the username
    goes out (D-197: no one's content in an alert); the page shows which
    traveller. Best effort: email and the admin notification targets."""
    from app import notify
    from app.config import settings
    base = (settings.public_base_url or "").rstrip("/")
    where = f"{base}/users" if base else "Administer → Users"
    text = (f"{user.username} asks to be linked to a traveller who is already on "
            f"trips. Link them or dismiss it on {where}.")
    try:
        notify.dispatch("accounts", "Traveller link request", text)
    except Exception:                                  # never fail the person's request
        log.warning("link request: admin notification failed")
    for admin in session.query(User).filter(User.is_admin.is_(True),
                                             User.is_active.is_(True)).all():
        if admin.email and admin.id != user.id:
            send_email(admin.email, "Run·dere: a traveller link request", text)


def _sso_only(request: Request):
    """On an SSO-only host (YONDER-164) nobody signs up or asks for a password
    reset — those bounce to the SSO sign-in. A reset LINK (/reset/<token>) still
    works there: reset emails are built from TX_PUBLIC_BASE_URL, often that same
    public host, and the new password is then used on a non-forced host."""
    from app import oidc
    if oidc.forced_on(request):
        return RedirectResponse("/login", status_code=303)
    return None


def _base_url(request: Request) -> str:
    return (settings.public_base_url or str(request.base_url)).rstrip("/")


# --------------------------------------------------------------------------- sharing (4.1)
def opt_out_blocker(user: User) -> str:
    """Why this user can't stop sharing ("" = they can). Always "" since D-220:
    accounts start private, so going private never waits on an email address.
    Kept because the app's user payload carries it (SPEC-4.2 §3.3)."""
    return ""


def reset_note(user: User) -> str:
    """What a private local account should know about a forgotten password
    ("" = nothing to say). A web admin can never set a private user's password
    or see their reset link, so without a reachable email only the server's
    operator can (`python -m app.cli set-password`, D-220)."""
    if user.auth_source != "local" or user.share_with_admins:
        return ""
    if user.managed_account:
        return "If you forget your password, a manager of your household can make you a new sign-in link."
    if not email_configured():
        return ("Email isn't set up on this server, so if you forget your password, "
                "only whoever runs the server can reset it. Admins in Run·dere can't.")
    if not user.email:
        return ("Add your email address so a forgotten password can be reset by email. "
                "Without one, only whoever runs the server can reset it.")
    return ""


def _audit(session: Session, user: User, actor: User | None, action: str,
           detail: str = "") -> None:
    session.add(AccountEvent(user_id=user.id, actor_id=actor.id if actor else None,
                             action=action, detail=(detail or None)))


def _notify_private(user: User, what: str) -> None:
    """Tell a person that an admin acted on their account. Everyone is told since
    D-211: support access lets admins look, not act."""
    if not user.email:
        return
    send_email(user.email, "An admin changed your Run·dere account",
               f"An administrator {what} on your Run·dere account "
               f"({user.username}).\n\nIf you didn't expect this, contact them.")


def _set_sharing(session: Session, user: User, share: bool,
                 duration: str = "standing") -> str:
    """Apply a support-access choice (D-211): `share` turns it on for `duration`
    (24h, 7d or standing), off otherwise. Returns an error message or ""."""
    from app import support
    user.sharing_prompt = False
    if share:
        try:
            support.grant(session, user, duration)
        except ValueError as exc:
            session.rollback()
            return str(exc)
    else:
        support.revoke(session, user)
    return ""


def _own_change_needs_confirming(request: Request, session: Session, user: User,
                                 admin: User) -> RedirectResponse | None:
    """An admin changing their OWN password or email on the Users page isn't asked
    for the current password there, so with a second step on they confirm it's
    them first, which takes a code (SPEC-17 §4, D-287)."""
    from app import confirm, second_step
    if (user.id == admin.id and second_step.enrolled(session, admin)
            and not confirm.is_fresh(request, admin)):
        return RedirectResponse(confirm.page_url("/users"), status_code=303)
    return None


# --------------------------------------------------------------------------- first-run setup
@router.get("/setup", response_class=HTMLResponse)
def setup_form(request: Request, session: Session = Depends(get_session)):
    if authn.user_count(session) > 0:
        return RedirectResponse("/login", status_code=303)
    return templates.TemplateResponse(request, "setup.html",
                                      {"travelers": _travelers(session), **_setup_ctx()})


def _setup_ctx() -> dict:
    """SPEC-17 §3: a new server's setup page offers "Require a second step", ticked."""
    from app import secretbox
    return {"mfa_forced": settings.mfa_required, "mfa_problem": secretbox.problem()}


@router.post("/setup")
def setup_submit(request: Request, username: str = Form(...), password: str = Form(...),
                 email: str = Form(""), traveler_id: str = Form("none"),
                 new_traveler: str = Form(""), second_step: str = Form(""),
                 session: Session = Depends(get_session)):
    if authn.user_count(session) > 0:
        return RedirectResponse("/login", status_code=303)
    if (problem := authn.email_problem(email)) is not None:          # required (D-220)
        return templates.TemplateResponse(
            request, "setup.html", {"travelers": _travelers(session), **_setup_ctx(), "error": problem,
                                    "username": username}, status_code=400)
    # The first traveller is the account holder → 'self' if a brand-new one.
    try:
        tid = authn.resolve_traveler(session, traveler_id=traveler_id,
                                     new_name=new_traveler, kind="self",
                                     reuse_existing=True)
        user = authn.create_user(session, username, password, email=email or None,
                                 is_admin=True, traveler_id=tid)
    except (authn.NotLinkable, authn.TravellerTaken) as e:          # D-249, D-117
        session.rollback()
        return templates.TemplateResponse(
            request, "setup.html", {"travelers": _travelers(session), **_setup_ctx(), "error": str(e),
                                    "username": username}, status_code=400)
    user.just_created = True
    from app import secretbox, second_step as steps
    from app.second_step_routes import sign_in
    if second_step != "1" and secretbox.available():
        steps.dismiss_notice(session, user)          # asked here, and answered
    # Everyone is asked for one only once this admin's own works (SPEC-17 §3):
    # stopping halfway leaves the server as if the box hadn't been ticked.
    return sign_in(request, session, user, "/",
                   turn_on=second_step == "1" and secretbox.available())


# --------------------------------------------------------------------------- self-service register
@router.get("/register", response_class=HTMLResponse)
def register_form(request: Request, session: Session = Depends(get_session)):
    if (blocked := _sso_only(request)) is not None:
        return blocked
    if not settings.auth_registration_open:
        return RedirectResponse("/login", status_code=303)
    return templates.TemplateResponse(request, "register.html", {"travelers": []})


@router.post("/register")
def register_submit(request: Request, username: str = Form(...), password: str = Form(...),
                    email: str = Form(""), traveler_id: str = Form("none"),
                    new_traveler: str = Form(""), household_manager: str = Form(""),
                    session: Session = Depends(get_session)):
    if (blocked := _sso_only(request)) is not None:
        return blocked
    if not settings.auth_registration_open:
        return RedirectResponse("/login", status_code=303)
    if session.query(User).filter_by(username=username.strip()).one_or_none():
        return templates.TemplateResponse(
            request, "register.html",
            {"travelers": [], "error": "That username is taken.",
             "username": username}, status_code=409)
    if (problem := authn.email_problem(email)) is not None:          # required (D-220)
        return templates.TemplateResponse(
            request, "register.html",
            {"travelers": [], "error": problem, "username": username}, status_code=400)
    if authn.email_in_use(session, email):
        return templates.TemplateResponse(
            request, "register.html",
            {"travelers": [],
             "error": "That email is already used by another account.",
             "username": username}, status_code=409)
    # Self-service only adds a NEW traveller (D-204). /register used to take ANY
    # traveller id, so a stranger could link to someone's and gain their trips (YONDER-293).
    error = _claim_problem(session, traveler_id, new_traveler)
    if error:
        return templates.TemplateResponse(
            request, "register.html",
            {"travelers": [], "error": error,
             "username": username}, status_code=409)
    user = authn.create_user(session, username, password, email=email or None,
                             is_admin=False, sharing_prompt=True)
    if household_manager.strip():
        landing = _ask_manager(request, session, user, new_traveler, household_manager, "/")
    else:
        _, ask = _claim_traveler(session, user, traveler_id, new_traveler)
        landing = _ask_page(request, ask, "/") if ask else None
    user.just_created = True
    # With a second step to set up first, "is that you?" waits: /account/sharing
    # asks who they are right after.
    from app.second_step_routes import sign_in
    resp = sign_in(request, session, user, "/", landing=landing)
    if landing is not None and resp is not landing:
        # The page isn't shown when a second step comes first, but the managers
        # still hear: sent afterwards, as always, whoever was named.
        resp.background = landing.background
    return resp


# --------------------------------------------------------------------------- forgot / reset
@router.get("/forgot", response_class=HTMLResponse)
def forgot_form(request: Request):
    if (blocked := _sso_only(request)) is not None:
        return blocked
    return templates.TemplateResponse(request, "forgot.html",
                                      {"smtp": email_configured()})


# Reset emails per client address (YONDER-293).
_forgot_limiter = RateLimiter(settings.forgot_rate_limit, settings.login_rate_window_seconds)


@router.post("/forgot", response_class=HTMLResponse)
def forgot_submit(request: Request, identifier: str = Form(...),
                  session: Session = Depends(get_session)):
    if (blocked := _sso_only(request)) is not None:
        return blocked
    ident = identifier.strip()
    # Each request can send an email: cap them per client address (YONDER-293).
    # Over the cap the page answers exactly as usual, and sends nothing.
    if not _forgot_limiter.allow(client_ip(request)):
        return templates.TemplateResponse(request, "forgot.html",
                                          {"smtp": email_configured(), "sent": True})
    user = (session.query(User).filter_by(username=ident).one_or_none()
            or session.query(User).filter(
                func.lower(User.email) == ident.lower()).first())
    # Neutral response regardless — never reveal whether an account exists.
    if user is not None and user.auth_source == "local":
        token = authn.create_reset_token(session, user)
        if user.email and email_configured():
            link = f"{_base_url(request)}/reset/{token}"
            send_email(user.email, "Reset your Run·dere password",
                       f"Use this link to set a new password (valid ~1 hour):\n\n{link}\n\n"
                       "If you didn't request this, ignore this email.")
    return templates.TemplateResponse(request, "forgot.html",
                                      {"smtp": email_configured(), "sent": True})


@router.get("/reset/{token}", response_class=HTMLResponse)
def reset_form(request: Request, token: str, session: Session = Depends(get_session)):
    user = authn.peek_reset_token(session, token)
    return templates.TemplateResponse(request, "reset.html",
                                      {"token": token, "valid": user is not None,
                                       "username": user.username if user else None})


@router.post("/reset/{token}")
def reset_submit(request: Request, token: str, password: str = Form(...),
                 confirm: str = Form(...), session: Session = Depends(get_session)):
    if password != confirm:
        return templates.TemplateResponse(
            request, "reset.html",
            {"token": token, "valid": True, "error": "Passwords did not match."},
            status_code=400)
    from app import second_step
    owner = authn.peek_reset_token(session, token)
    known = second_step.known_browser(request, session, owner) if owner is not None else None
    user = authn.consume_reset_token(session, token, password)
    if user is None:
        return templates.TemplateResponse(
            request, "reset.html", {"token": token, "valid": False}, status_code=400)
    second_step.give_back(session, user)
    resp = RedirectResponse("/login?msg=reset", status_code=303)
    if known:
        # A new password ends every remembered browser but the one it was set in,
        # or resetting it because someone is guessing would shut the person out.
        second_step.remember_browser(request, resp, session, user, known)
    return resp


# --------------------------------------------------------------------------- your account
# What the account page lists under "Recent changes to how you sign in". Where no
# email reaches someone, this is how they find out (SPEC-17 §3.1).
_SIGN_IN_EVENTS = {
    "account_created": "account created", "email_changed": "email address changed",
    "email_set": "email address set", "password_changed": "password changed",
    "password_set": "password set", "password_reset": "password reset with a link sent to the email address",
    "sso_linked": "single sign-on linked", "mfa_set_up": "second step set up",
    "mfa_replaced": "second step replaced", "mfa_removed": "second step removed",
    "mfa_cleared": "second step cleared", "mfa_confirmed": "second step or address confirmed",
    "mfa_recovery_made": "new recovery codes made", "mfa_recovery_used": "recovery code used",
    "mfa_link_shown": "setup link handed over",
    "mfa_codes_blocked": "too many wrong codes, after the right password",
    "mfa_codes_stopped": "codes paused after many wrong ones",
    "access_reviewed": "you looked through what can reach your trips",
    "password_sign_in_on": "password sign-in turned on",
    "password_sign_in_off": "password sign-in turned off",
    # What a household's managers do to an account they manage (SPEC-16 §4.1).
    "household_account_created": "account created",
    "household_sign_in_link": "sign-in link made, signed out everywhere",
    "household_password_set": "password chosen by whoever had a manager's sign-in link",
    "household_step_cleared": "second step cleared",
    "household_signed_out": "signed out everywhere",
    "household_account_off": "account turned off", "household_account_on": "account turned on",
    "household_account_confirmed": "account confirmed",
    "household_account_refused": "account said to be somebody else's",
    "household_deletion_asked": "deletion asked for",
    "household_deletion_off": "deletion cancelled",
    "sso_allowed": "single sign-on allowed by username",
    "account_opened_again": "account opened again with a one-time link",
    "signed_out_everywhere": "signed out everywhere",
    "household_released": "account released: it isn't managed any more",
    "released_from_household": "account released: it isn't managed any more"}


# Those that happen in the ordinary course, listed after the rest.
_ROUTINE = {"mfa_recovery_made", "mfa_recovery_used", "mfa_codes_blocked"}


def _sign_in_log(session: Session, user: User) -> list[dict]:
    """One line for each kind of change and who made it, with how often: nobody
    can push one off the page by repeating another."""
    lines: dict = {}
    for e in (session.query(AccountEvent)
              .filter(AccountEvent.user_id == user.id, AccountEvent.action.in_(_SIGN_IN_EVENTS))
              .order_by(AccountEvent.at.desc())):
        by = ("" if e.action.startswith("mfa_codes") or e.action in ("household_password_set", "password_reset")
              else "you" if e.actor_id == user.id
              else "on the server" if not e.actor_id
              else "a household manager" if e.action.startswith("household_") else "an admin")
        line = lines.setdefault((e.action, by), {
            "at": e.at, "by": by, "times": 0, "routine": e.action in _ROUTINE,
            "text": _SIGN_IN_EVENTS[e.action] + (
                f" to {e.detail}" if e.action == "email_changed" and e.detail else "")})
        line["times"] += 1
        line["first"] = e.at
    return sorted(lines.values(), key=lambda line: line["routine"])


def _account_ctx(session: Session, user: User, *, sso_here: bool = False, **extra) -> dict:
    from app import demo, oauth, second_step, support, themes
    return {"u": user,
            # SPEC-17: is my own second step on, and may this page offer it?
            "own_step": second_step.enrolled(session, user),
            "sign_in_log": _sign_in_log(session, user),
            "step_available": settings.auth_required and not demo.enabled(),
            "smtp": email_configured(), "reset_note": reset_note(user),
            "support_on": scope.support_live(user), "support_until": support.until(user),
            "support_views": support.recent_views(session, user),
            # SPEC-16 §4.1: nothing about being managed is hidden from the person.
            "managed": managed_accounts.managed(session, user.id) is not None,
            "managers": [m.username for m in scope.managers_of(session, user.id)],
            "manager_views": support.recent_views(session, user, action="household_viewed",
                                                  otherwise="a manager"),
            "can_link_sso": authn.named_by_a_manager(session, user) and sso_here,
            "apps": oauth.connected_apps(session, user),
            "pats": oauth.list_pats(session, user),
            # D-241: no export without accounts (sign-in off) or on a demo server.
            "export_available": _export_available(),
            # Account › Appearance (SPEC-8 §15): every theme in the manifest, never
            # a fixed list (D-240). `chosen` is what is stored (a theme or Surprise
            # me, D-257); `current_theme` is what is drawn today.
            "themes": themes.picker(), "chosen": user.ui_theme or themes.BASE,
            "current_theme": themes.for_account(user, session),
            "theme_names": {t["id"]: t["name"] for t in themes.picker()},
            # D-258: admins choose the theme new accounts start with.
            "default_theme": (themes.default_choice(session)
                              if scope.is_admin(user) else None),
            "msg": "", "err": "", **extra}


def _export_available() -> bool:
    from app import demo
    return settings.auth_required and not demo.enabled()


@router.get("/account", response_class=HTMLResponse)
def account_page(request: Request, msg: str = "", err: str = "",
                 user: User = Depends(authn.current_user),
                 session: Session = Depends(get_session)):
    from app import oidc
    return templates.TemplateResponse(request, "account.html", _account_ctx(
        session, user, msg=msg, err=err, sso_here=oidc.offered_on(request)))


# --------------------------------------------------------------------------- connected apps + API tokens (YONDER-107)
@router.post("/account/connected-apps/{grant_id}/revoke")
def account_revoke_app(grant_id: str, next: str = Form(""),
                       user: User = Depends(authn.current_user),
                       session: Session = Depends(get_session)):
    from app import oauth
    from app.models import OAuthGrant
    # Back to the Capture guide it was disconnected from (YONDER-257) — only
    # ever a page of ours, never an outside address.
    back = next if next.startswith("/capture/setup?tab=") else "/account"
    sep = "&" if "?" in back else "?"
    grant = session.get(OAuthGrant, grant_id)
    if grant is None or grant.user_id != user.id:
        return RedirectResponse(f"{back}{sep}err=No+such+connected+app", status_code=303)
    oauth.revoke_grant(session, grant, actor_id=user.id)
    return RedirectResponse(f"{back}{sep}msg=Disconnected", status_code=303)


@router.post("/account/tokens", response_class=HTMLResponse)
def account_create_token(request: Request, name: str = Form(""), days: str = Form(""),
                         user: User = Depends(authn.current_user),
                         session: Session = Depends(get_session)):
    """Create a personal API token. The value is rendered once, in this
    response — never put in a redirect URL, never stored in the clear."""
    from app import oauth
    try:
        n_days = int(days) if days.strip() else None
    except ValueError:
        n_days = None
    if n_days is not None and not (1 <= n_days <= 3650):
        return RedirectResponse("/account?err=Expiry+must+be+1-3650+days", status_code=303)
    # Web only: a token acts without a person there, so it is never the way to
    # make another one, and it records whether THIS session passed a second step
    # (SPEC-17 §3, D-287).
    if request.headers.get("authorization"):
        raise HTTPException(status_code=403, detail="this is only available on the web")
    passed = user.passed_second_step
    user = session.get(User, user.id)
    row, opaque = oauth.create_pat(session, user, name, n_days, mfa=passed)
    resp = templates.TemplateResponse(request, "account.html", _account_ctx(
        session, user, new_token=opaque, new_token_name=row.name,
        msg="Token created — copy it now, it won't be shown again."))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.post("/account/tokens/{token_id}/revoke")
def account_revoke_token(token_id: str, user: User = Depends(authn.current_user),
                         session: Session = Depends(get_session)):
    from app import oauth
    if not oauth.revoke_pat(session, user, token_id):
        return RedirectResponse("/account?err=No+such+token", status_code=303)
    return RedirectResponse("/account?msg=Token+revoked", status_code=303)


@router.post("/account/appearance")
def account_set_appearance(ui_theme: str = Form(""), scenery: str = Form(""),
                           theme_every: str = Form(""),
                           theme_fallback: str | None = Form(None),
                           user: User = Depends(authn.first_party_user),
                           session: Session = Depends(get_session)):
    """Your own theme and scenery switch (D-237, D-239), the web's twin of
    PATCH /api/v1/auth/me, first-party only like it (a bearer token from a
    connected app or an API token gets 403). Only the caller's own row is written. An unchecked box sends nothing, so scenery is
    on only when the box was ticked. `random` is Surprise me, every `theme_every`
    (D-257)."""
    from app import themes
    if not themes.is_choice(ui_theme):
        return RedirectResponse("/account?err=Choose+one+of+the+themes#appearance",
                                status_code=303)
    user = session.get(User, user.id)
    user.ui_theme = ui_theme
    if theme_every in themes.EVERY:
        user.theme_every = theme_every
    if theme_fallback is not None:        # D-259: Match my next trip's "Otherwise"
        user.theme_fallback = theme_fallback if themes.is_fallback(theme_fallback) else None
    user.scenery = scenery == "1"
    session.commit()
    return RedirectResponse("/account?msg=Appearance+saved#appearance", status_code=303)


@router.post("/account/day-start")
def account_set_day_start(day_start_time: str = Form(""),
                          user: User = Depends(authn.first_party_user),
                          session: Session = Depends(get_session)):
    """Your day start (SPEC-8 §16.3, D-253): an item dropped onto an empty day
    is proposed for this time. The web's twin of PATCH /api/v1/auth/me's
    day_start_time, and like it writes only the caller's own row."""
    import re
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", day_start_time or ""):
        return RedirectResponse("/account?err=Give+a+time+like+08:00#day-start", status_code=303)
    user = session.get(User, user.id)
    user.day_start_time = day_start_time
    session.commit()
    return RedirectResponse("/account?msg=Day+start+saved#day-start", status_code=303)


@router.post("/account/default-theme")
def account_set_default_theme(request: Request, default_theme: str = Form(""),
                              session: Session = Depends(get_session)):
    """The theme new accounts start with (D-258), admins only. Existing
    accounts keep what they have."""
    from app import themes
    admin = authn.require_admin(request)
    try:
        themes.set_default_choice(session, default_theme, admin)
    except ValueError:
        return RedirectResponse("/account?err=Choose+one+of+the+themes#default-theme",
                                status_code=303)
    return RedirectResponse("/account?msg=Default+theme+saved#default-theme", status_code=303)


@router.post("/account/email")
def account_set_email(request: Request, email: str = Form(""),
                      current_password: str = Form(""), code: str = Form(""),
                      user: User = Depends(authn.current_user),
                      session: Session = Depends(get_session)):
    from app import second_step
    proven = second_step.proven_session(session, user, user.passed_second_step)
    user = session.get(User, user.id)
    # Reset links go to this address, so changing it is as sensitive as the
    # password itself: a hijacked session must not be able to redirect them.
    problem = second_step.reauthenticate(request, session, user, current_password, code)
    if problem:
        return RedirectResponse(f"/account?err={quote_plus(problem)}", status_code=303)
    error = authn.set_user_email(session, user, email, actor=user, proven=proven)
    if error:
        return RedirectResponse(f"/account?err={quote_plus(error)}", status_code=303)
    return RedirectResponse("/account?msg=Email+saved", status_code=303)


@router.post("/account/password")
def account_set_password(request: Request, current_password: str = Form(""),
                         password: str = Form(""), confirm: str = Form(""), code: str = Form(""),
                         user: User = Depends(authn.current_user),
                         session: Session = Depends(get_session)):
    passed = user.passed_second_step
    user = session.get(User, user.id)
    if user.auth_source != "local":
        return RedirectResponse("/account?err=Your+password+is+managed+by+your+sign-in+provider",
                                status_code=303)
    if not password or password != confirm:           # before a code is spent on it
        return RedirectResponse("/account?err=New+passwords+did+not+match",
                                status_code=303)
    from app import second_step
    problem = second_step.reauthenticate(request, session, user, current_password, code)
    if problem:
        return RedirectResponse(f"/account?err={quote_plus(problem)}", status_code=303)
    known = second_step.known_browser(request, session, user)
    authn.set_own_password(session, user, password)   # signs out every other session…
    resp = RedirectResponse("/account?msg=Password+changed", status_code=303)
    if second_step.enrolled(session, user):
        # It came with a code, so whoever was guessing them has lost the password.
        second_step.forgive_codes(session, user)
        if known or not second_step.is_recovery_code(code):
            second_step.remember_browser(request, resp, session, user, known)
    # …but keep this one signed in, with what it had passed (D-287).
    authn.set_session_cookie(resp, authn.issue_web_token(user, mfa=passed))
    return resp


@router.post("/account/removed-read")
def account_removed_read(user: User = Depends(web_user), session: Session = Depends(get_session)):
    """They read what was taken off their account while it waited (SPEC-16 §4.1)."""
    managed_accounts.removed_read(session, user)
    return RedirectResponse("/", status_code=303)


@router.post("/account/sign-out-everywhere")
def account_sign_out_everywhere(user: User = Depends(web_user),
                                session: Session = Depends(get_session)):
    """Every other browser, the apps, connected apps and API tokens; not this browser."""
    passed = user.passed_second_step
    user = session.get(User, user.id)
    authn.end_sessions(session, user)
    _audit(session, user, user, "signed_out_everywhere")
    session.commit()
    resp = RedirectResponse("/account?msg=Signed+out+everywhere+else", status_code=303)
    authn.set_session_cookie(resp, authn.issue_web_token(user, mfa=passed))
    return resp


@router.get("/account/email-required", response_class=HTMLResponse)
def email_required_page(request: Request, next: str = "/",
                        user: User = Depends(authn.current_user),
                        session: Session = Depends(get_session)):
    """D-220: a local account adds its email before anything else. Asked at every
    visit until it has one; signing out is the only other way out."""
    if not authn.needs_email(user):
        return RedirectResponse(_safe_next(next), status_code=303)
    from app import second_step
    return templates.TemplateResponse(request, "email_required.html", {
        "u": user, "next": _safe_next(next), "own_step": second_step.enrolled(session, user),
        "error": request.query_params.get("err", "")})


@router.post("/account/email-required")
def email_required_submit(request: Request, email: str = Form(""),
                          current_password: str = Form(""), code: str = Form(""),
                          next: str = Form("/"), user: User = Depends(authn.current_user),
                          session: Session = Depends(get_session)):
    """Save the address. The password is asked again, as on /account/email:
    resets go to this address, so a hijacked session must not be able to set it."""
    from app import second_step
    proven = second_step.proven_session(session, user, user.passed_second_step)
    user = session.get(User, user.id)
    dest = _safe_next(next)
    back = f"/account/email-required?next={quote_plus(dest)}"
    problem = second_step.reauthenticate(request, session, user, current_password, code)
    if problem:
        return RedirectResponse(f"{back}&err={quote_plus(problem)}", status_code=303)
    error = authn.set_user_email(session, user, email, actor=user, proven=proven)
    if error:
        return RedirectResponse(f"{back}&err={quote_plus(error)}", status_code=303)
    return RedirectResponse(dest, status_code=303)


@router.post("/account/support-notice")
def support_notice_dismiss(user: User = Depends(authn.current_user),
                           session: Session = Depends(get_session)):
    """Dismiss the one-time D-211 notice."""
    user = session.get(User, user.id)
    user.support_notice = False
    session.commit()
    return RedirectResponse("/account#sharing", status_code=303)


@router.get("/account/sharing", response_class=HTMLResponse)
def sharing_prompt_page(request: Request, next: str = "/",
                        user: User = Depends(authn.current_user),
                        session: Session = Depends(get_session)):
    # A self-registered/SSO account with no traveller also says who it is here
    # (YONDER-145) — otherwise its profile pages dead-end at "ask an admin".
    travelers = [] if user.traveler_id is None else None    # name only (D-204)
    return templates.TemplateResponse(request, "sharing.html", {
        "u": user, "next": _safe_next(next), "reset_note": reset_note(user),
        "travelers": travelers})


@router.post("/account/sharing")
def sharing_choose(request: Request, choice: str = Form(""), next: str = Form("/account"),
                   duration: str = Form("standing"),
                   traveler_id: str = Form("none"), new_traveler: str = Form(""),
                   household_manager: str = Form(""),
                   user: User = Depends(authn.current_user),
                   session: Session = Depends(get_session)):
    user = session.get(User, user.id)
    asks_manager = user.traveler_id is None and household_manager.strip()
    error, ask = ("", None) if asks_manager else _claim_traveler(
        session, user, traveler_id, new_traveler)
    if error:
        dest = f"/account/sharing?next={quote_plus(_safe_next(next))}&err={quote_plus(error)}"
        return RedirectResponse(dest, status_code=303)
    # Only an explicit "share" opts in: a blank or unknown choice stays private (D-220).
    error = _set_sharing(session, user, choice == "share", duration)
    dest = _safe_next(next)
    if error:
        sep = "&" if "?" in dest else "?"
        if dest.startswith("/account/sharing"):
            return RedirectResponse(f"/account/sharing?err={quote_plus(error)}", status_code=303)
        return RedirectResponse(f"{dest}{sep}err={quote_plus(error)}", status_code=303)
    if asks_manager:
        return _ask_manager(request, session, user, new_traveler, household_manager, dest)
    if ask:                                       # D-250: is that you? then carry on
        return _ask_page(request, ask, dest)
    return RedirectResponse(dest, status_code=303)


@router.get("/account/traveller", response_class=HTMLResponse)
def traveller_page(request: Request, next: str = "/account",
                   user: User = Depends(authn.current_user),
                   session: Session = Depends(get_session)):
    """Self-service traveller link for an unlinked account (YONDER-145)."""
    if user.traveler_id is not None:
        return RedirectResponse(_safe_next(next), status_code=303)
    pending = _asked_admins(session, user)
    return templates.TemplateResponse(request, "traveller.html", {
        "next": _safe_next(next), "travelers": [],              # name only (D-204)
        # Every other request waits, whatever became of it (SPEC-16 §6).
        "asked": pending is None and user.link_requested_at is not None,
        "pending": pending.display_name if pending else None})


@router.post("/account/traveller")
def traveller_link(request: Request, next: str = Form("/account"),
                   traveler_id: str = Form("none"), new_traveler: str = Form(""),
                   household_manager: str = Form(""),
                   user: User = Depends(authn.current_user),
                   session: Session = Depends(get_session)):
    user = session.get(User, user.id)
    if user.traveler_id is None and household_manager.strip():
        return _ask_manager(request, session, user, new_traveler, household_manager, next)
    error, ask = _claim_traveler(session, user, traveler_id, new_traveler)
    if error:
        return RedirectResponse(f"/account/traveller?next={quote_plus(_safe_next(next))}"
                                f"&err={quote_plus(error)}", status_code=303)
    if ask:
        return _ask_page(request, ask, next)
    return RedirectResponse(_safe_next(next), status_code=303)


@router.post("/account/traveller/request")
def traveller_request(request: Request, next: str = Form("/"), name: str = Form(""),
                      user: User = Depends(authn.current_user),
                      session: Session = Depends(get_session)):
    """D-250: "Yes, that's me": ask an admin to link this account to the
    traveller with that name. Nothing is linked until an admin approves (D-204);
    the person carries on unlinked. One request at a time: a new one replaces it.
    For someone in the account's own household, its managers are asked instead."""
    user = session.get(User, user.id)
    dest = _safe_next(next)
    if user.traveler_id is not None:
        return RedirectResponse(dest, status_code=303)
    traveller = _named_traveler(session, name, user)
    if traveller is None:                          # renamed or gone meanwhile
        return RedirectResponse(f"/account/traveller?next={quote_plus(dest)}", status_code=303)
    if traveller.household_id is not None:
        return _ask_manager(request, session, user, name, None, dest)
    first = _asked_admins(session, user) is not traveller
    user.requested_traveler_id, user.requested_household_id = traveller.id, None
    user.link_requested_at = datetime.now(timezone.utc)
    if first:
        _audit(session, user, user, "link_requested", str(traveller.id))
    session.commit()
    if first:                                      # no repeat alerts for the same ask
        _notify_link_request(session, user)
    return RedirectResponse(dest, status_code=303)


@router.post("/account/traveller/request/cancel")
def traveller_request_cancel(next: str = Form("/account/traveller"),
                             user: User = Depends(authn.current_user),
                             session: Session = Depends(get_session)):
    user = session.get(User, user.id)
    if user.link_requested_at is not None:
        _answered(user)
        _audit(session, user, user, "link_request_cancelled")
        session.commit()
    return RedirectResponse(_safe_next(next), status_code=303)


def _asked_admins(session: Session, user: User) -> TravelerIdentity | None:
    """The traveller an admin is asked to link this account to. Never one in a
    household, or a request made to one: those are its managers' (SPEC-16 §6)."""
    if user.requested_traveler_id is None or user.requested_household_id is not None:
        return None
    traveller = session.get(TravelerIdentity, user.requested_traveler_id)
    # Nor a name on a linked trip: SQLite gives a deleted traveller's id out again.
    return traveller if (traveller is not None and traveller.household_id is None
                         and traveller.link_id is None) else None


def _answered(user: User) -> None:
    user.requested_traveler_id = user.requested_household_id = user.link_requested_at = None


def _safe_next(nxt: str) -> str:
    """Only same-site paths (no scheme/host) — never an open redirect."""
    from app.authn_routes import _safe_next as safe
    return safe((nxt or "/").strip())


# --------------------------------------------------------------------------- admin: Users
@router.get("/users", response_class=HTMLResponse)
def users_page(request: Request, msg: str = "", err: str = "", link: str = "",
               link_for: str = "", admin: User = Depends(authn.require_admin),
               session: Session = Depends(get_session)):
    users = session.query(User).order_by(User.username).all()
    tmap = {t.id: t for t in _travelers(session)}
    # D-250: who asks to be linked to which traveller (placeholder guests too).
    # Someone in a household is its managers' to answer (SPEC-16 §6).
    asked = {u.requested_traveler_id for u in users if u.requested_traveler_id is not None
             and u.requested_household_id is None}
    amap = ({t.id: t for t in session.query(TravelerIdentity)
             .filter(TravelerIdentity.id.in_(asked), scope.own_people(),
                     TravelerIdentity.household_id.is_(None)).all()} if asked else {})
    requests = {u.id: amap[u.requested_traveler_id] for u in users
                if u.requested_traveler_id in amap and u.traveler_id is None
                and u.requested_household_id is None}
    from app import second_step, secretbox
    from app.models import UserMfa
    steps = {i for (i,) in session.query(UserMfa.user_id)
             .filter(UserMfa.confirmed_at.isnot(None)).all()}
    return templates.TemplateResponse(request, "users.html", {
        # SPEC-17 §3: Sign-in security.
        "steps": steps, "step_required": second_step.required(session),
        "step_forced": settings.mfa_required, "step_problem": secretbox.problem(),
        "step_problem_mine": second_step.not_proven(session, admin, need_step=True),
        "step_seen": {u.id: second_step.seen(session, u) for u in users},
        "step_recent": second_step.recent(session, admin),
        "step_seen_recent": second_step.seen_recent(session, admin), "step_counts": second_step.affected(session),
        "step_mail": {u.id: second_step.link_reaches(u) and not second_step.email_doubted(u)
                      for u in users},
        "step_without": [u for u in users if u.is_active and u.id not in steps],
        "step_waiting": second_step.waiting(session),
        # SPEC-16 §4.1: that an account is managed, and never by whom.
        "waits": {i for (i,) in session.query(AccountMark.user_id)
                  .filter(scope.mark_in_doubt(session)).all()},
        "sso_named": ({u.id for u in users if authn.named_by_a_manager(session, u)}
                      if settings.oidc_enabled or settings.auth_proxy_header_trust else set()),
        "managed": {i for (i,) in session.query(HouseholdMember.user_id)
                    .filter(HouseholdMember.managed.is_(True)).all()},
        "household_accounts": managed_accounts.server_allows(session),
        "household_accounts_closed": managed_accounts.closed_here(request),
        "users": users, "travelers": _travelers(session), "tmap": tmap,
        "requests": requests,
        "support": {u.id: scope.support_live(u) for u in users},
        "me": admin, "registration_open": settings.auth_registration_open,
        "smtp": email_configured(), "smtp_summary": smtp_summary(),
        "msg": msg, "err": err, "link": link, "link_for": link_for,
        # D-242: counts only; an admin can't see the trips (D-211).
        "deletion_available": deletion.available(), "grace_days": deletion.GRACE_DAYS,
        "deletion_preview": ({u.id: deletion.preview(session, u) for u in users
                              if u.deletion_due_at is None}
                             if deletion.available() else {}),
        "default_quota_mb": settings.document_quota_mb})


def _private(user: User, admin: User) -> bool:
    """Someone else's account. An admin never sets another person's password or
    email, nor sees their reset link: support access is view-only (D-211), and
    signing in as someone would make it anything but."""
    return user.id != admin.id


_NO_PASSWORD = "That account signs in with a sign-in provider, so it has no password here."


def _u(session, user_id: str) -> User | None:
    return session.get(User, user_id)


@router.post("/users/create")
def users_create(request: Request, username: str = Form(...), password: str = Form(...),
                 email: str = Form(""), is_admin: str = Form(""),
                 traveler_id: str = Form("none"), new_traveler: str = Form(""),
                 admin: User = Depends(authn.require_admin),
                 session: Session = Depends(get_session)):
    from app import second_step
    passed = admin.passed_second_step              # before a commit can refresh `admin`
    if is_admin and (problem := second_step.not_proven(session, admin, need_step=False)):
        return RedirectResponse(f"/users?err={quote_plus(problem)}", status_code=303)
    if session.query(User).filter_by(username=username.strip()).one_or_none():
        return RedirectResponse("/users?err=That+username+is+taken", status_code=303)
    if email.strip() and authn.email_in_use(session, email):
        return RedirectResponse("/users?err=That+email+is+already+in+use", status_code=303)
    try:
        tid = authn.resolve_traveler(session, traveler_id=traveler_id, new_name=new_traveler,
                                     reuse_existing=True)    # admin: typing a name = picking it
        made = authn.create_user(session, username, password, email=email or None,
                                 is_admin=bool(is_admin), traveler_id=tid, by=admin,
                                 doubted=not second_step.proven_session(session, admin, passed))
    except (authn.NotLinkable, authn.TravellerTaken) as e:   # D-249: promote them first
        return RedirectResponse(f"/users?err={quote_plus(str(e))}", status_code=303)
    if is_admin:
        second_step.admin_made(session, made, admin)
    return RedirectResponse(f"/users?msg=Created+{username.strip()}", status_code=303)


@router.post("/users/{user_id}/password")
def users_set_password(request: Request, user_id: str, password: str = Form(...),
                       admin: User = Depends(authn.require_admin),
                       session: Session = Depends(get_session)):
    user = _u(session, user_id)
    if user is None:
        return RedirectResponse("/users?err=No+such+user", status_code=303)
    if _private(user, admin):
        return RedirectResponse(
            "/users?err=" + quote_plus(f"An admin can't set {user.username}'s password: send a "
                                       "reset link instead (it's emailed to them)."),
            status_code=303)
    if user.auth_source != "local":
        return RedirectResponse("/users?err=" + quote_plus(_NO_PASSWORD), status_code=303)
    if (first := _own_change_needs_confirming(request, session, user, admin)) is not None:
        return first
    authn.set_own_password(session, user, password, "password_set")
    return RedirectResponse(f"/users?msg=Password+set+for+{user.username}", status_code=303)


@router.post("/users/test-email")
def users_test_email(to: str = Form(""), admin: User = Depends(authn.require_admin)):
    """Send a test message so SMTP misconfiguration shows up here, not as a
    reset email that silently never arrives. Admin-only, so the real error is
    shown."""
    to = to.strip() or (admin.email or "")
    if not email_configured():
        return RedirectResponse("/users?err=SMTP+is+not+configured+(TX_SMTP_*)",
                                status_code=303)
    if not to:
        return RedirectResponse("/users?err=Enter+an+address+to+send+the+test+to",
                                status_code=303)
    try:
        deliver(to, "Run·dere test email",
                "This is a test from Run·dere. Password-reset emails will arrive "
                "the same way.")
    except Exception as e:
        from app.email import explain
        return RedirectResponse(f"/users?err={quote_plus('Test email failed: ' + explain(e))}",
                                status_code=303)
    return RedirectResponse(f"/users?msg={quote_plus(f'Test email sent to {to}')}",
                            status_code=303)


@router.post("/users/{user_id}/email")
def users_set_email(request: Request, user_id: str, email: str = Form(""),
                    admin: User = Depends(authn.require_admin),
                    session: Session = Depends(get_session)):
    user = _u(session, user_id)
    if user is None:
        return RedirectResponse("/users?err=No+such+user", status_code=303)
    if _private(user, admin):
        return RedirectResponse(
            "/users?err=" + quote_plus(f"Only {user.username} can change their email."),
            status_code=303)
    if (first := _own_change_needs_confirming(request, session, user, admin)) is not None:
        return first
    from app import second_step                 # their own address, so as on /account/email
    error = authn.set_user_email(
        session, user, email, actor=admin,
        proven=second_step.proven_session(session, admin, admin.passed_second_step))
    if error:
        return RedirectResponse(f"/users?err={quote_plus(error)}", status_code=303)
    _audit(session, user, admin, "email_set")
    session.commit()
    return RedirectResponse(f"/users?msg=Email+updated+for+{user.username}", status_code=303)


@router.post("/users/{user_id}/quota")
def users_set_quota(user_id: str, quota_mb: str = Form(""),
                    admin: User = Depends(authn.require_admin),
                    session: Session = Depends(get_session)):
    """An admin raises (or resets) one person's file-storage quota (SPEC-8 D-196).
    The quota is the server's room, not the person's data, so it's settable
    whatever their admin-sharing choice; blank = the deployment default."""
    user = _u(session, user_id)
    if user is None:
        return RedirectResponse("/users?err=No+such+user", status_code=303)
    raw = (quota_mb or "").strip()
    if raw and (not raw.isdigit() or not 1 <= int(raw) <= 1_000_000):
        return RedirectResponse("/users?err=" + quote_plus("Quota is a whole number of MB"),
                                status_code=303)
    user.document_quota_mb = int(raw) if raw else None
    _audit(session, user, admin, "document_quota_set")
    session.commit()
    return RedirectResponse(f"/users?msg=File+quota+updated+for+{user.username}",
                            status_code=303)


@router.post("/users/{user_id}/reset-link")
def users_reset_link(request: Request, user_id: str, seen: str = Form(""),
                     admin: User = Depends(authn.require_admin),
                     session: Session = Depends(get_session)):
    user = _u(session, user_id)
    if user is None:
        return RedirectResponse("/users?err=No+such+user", status_code=303)
    if user.auth_source != "local":
        return RedirectResponse("/users?err=" + quote_plus(_NO_PASSWORD), status_code=303)
    if (first := _own_change_needs_confirming(request, session, user, admin)) is not None:
        return first
    if _private(user, admin):
        # Someone else's account: the link goes to their own inbox, never to the
        # admin (otherwise an admin could reset and sign in as them, D-211). It goes
        # to the address the admin was shown, never one changed since (SPEC-17 §3.1).
        from app.second_step_routes import CHANGED, changed_since
        if changed_since(session, user, seen):
            return RedirectResponse(f"/users?err={quote_plus(CHANGED)}", status_code=303)
        to = user.email
        if not (email_configured() and user.email):
            return RedirectResponse(
                "/users?err=" + quote_plus(f"Can't reach {user.username} by email — "
                                           "check the email settings."), status_code=303)
        token = authn.create_reset_token(session, user)
        send_email(to, "Reset your Run·dere password",
                   "An administrator sent you a password-reset link (valid ~1 hour):\n\n"
                   f"{_base_url(request)}/reset/{token}\n\n"
                   "If you didn't ask for this, you can ignore it.")
        _audit(session, user, admin, "reset_link_emailed")
        session.commit()
        return RedirectResponse(f"/users?msg=Reset+link+emailed+to+{user.username}",
                                status_code=303)
    token = authn.create_reset_token(session, user)
    _audit(session, user, admin, "reset_link_shown")
    session.commit()
    link = f"{_base_url(request)}/reset/{token}"
    return RedirectResponse(f"/users?link={link}&link_for={user.username}", status_code=303)


@router.post("/users/{user_id}/admin")
def users_toggle_admin(user_id: str, admin: User = Depends(authn.require_admin),
                       session: Session = Depends(get_session)):
    user = _u(session, user_id)
    if user is None:
        return RedirectResponse("/users?err=No+such+user", status_code=303)
    if user.id == admin.id:
        return RedirectResponse("/users?err=You+can%27t+change+your+own+admin+role", status_code=303)
    # An admin who is deactivated or waiting to be deleted (D-242) doesn't count:
    # the server must keep one who can act. The admins are locked first so two
    # changes at once can't both pass the count.
    from app import second_step
    if not user.is_admin and (problem := second_step.not_proven(session, admin, need_step=False)):
        return RedirectResponse(f"/users?err={quote_plus(problem)}", status_code=303)
    deletion.lock_admins(session)
    deletion.lock_user(session, user.id)
    if user.is_admin and deletion.usable_admins(session, without=user.id) == 0:
        return RedirectResponse("/users?err=Can%27t+remove+the+last+admin", status_code=303)
    if not user.is_admin and scope.looked_after(session, user)[1]:
        return RedirectResponse("/users?err=" + quote_plus(
            f"{user.username} can't sign in: only a manager's password made or opened that account. "
            "Find out whose it is, and open it again first."), status_code=303)
    if not user.is_admin:                      # an admin is never managed (D-286)
        managed_accounts.by_admin(session, user.id, admin.id)
    user.is_admin = not user.is_admin
    _audit(session, user, admin, "admin_on" if user.is_admin else "admin_off")
    session.commit()
    _notify_private(user, "granted you admin" if user.is_admin else "removed your admin role")
    if user.is_admin:
        second_step.admin_made(session, user, admin)
    return RedirectResponse(f"/users?msg=Updated+{user.username}", status_code=303)


@router.post("/users/{user_id}/active")
def users_toggle_active(user_id: str, admin: User = Depends(authn.require_admin),
                        session: Session = Depends(get_session)):
    user = _u(session, user_id)
    if user is None:
        return RedirectResponse("/users?err=No+such+user", status_code=303)
    if user.id == admin.id:
        return RedirectResponse("/users?err=You+can%27t+deactivate+yourself", status_code=303)
    deletion.lock_admins(session)              # as above: count under the lock
    deletion.lock_user(session, user.id)
    if user.is_active and deletion.last_admin(session, user):
        return RedirectResponse("/users?err=Can%27t+deactivate+the+last+active+admin",
                                status_code=303)
    user.is_active = not user.is_active
    managed_accounts.admin_switched(session, user.id)
    if not user.is_active:                     # opened again, it doesn't come back (D-300)
        household_sharing.account_closed(session, user.id)
    authn.end_sessions(session, user)          # kick out any live sessions on deactivate
    _audit(session, user, admin, "activated" if user.is_active else "deactivated")
    session.commit()
    _notify_private(user, "reactivated your account" if user.is_active
                    else "deactivated your account")
    return RedirectResponse(f"/users?msg=Updated+{user.username}", status_code=303)


@router.post("/users/{user_id}/traveler")
def users_link_traveler(user_id: str, traveler_id: str = Form("none"),
                        new_traveler: str = Form(""),
                        admin: User = Depends(authn.require_admin),
                        session: Session = Depends(get_session)):
    user = _u(session, user_id)
    if user is None:
        return RedirectResponse("/users?err=No+such+user", status_code=303)
    try:
        tid = authn.resolve_traveler(session, traveler_id=traveler_id, new_name=new_traveler,
                                     reuse_existing=True)    # admin: as picking it
        authn.link_traveller(session, user, tid)
    except (authn.NotLinkable, authn.TravellerTaken) as e:   # D-249: promote them first
        return RedirectResponse(f"/users?err={quote_plus(str(e))}", status_code=303)
    _answered(user)                                                # D-250
    _audit(session, user, admin, "traveller_linked", str(user.traveler_id or ""))
    session.commit()
    _notify_private(user, "changed which traveller your account is linked to")
    return RedirectResponse(f"/users?msg=Linked+traveller+for+{user.username}", status_code=303)


@router.post("/users/{user_id}/traveler/approve")
def users_approve_link(user_id: str, admin: User = Depends(authn.require_admin),
                       session: Session = Depends(get_session)):
    """D-250: link the account to the traveller it asked for, in one step. A
    placeholder guest (D-100) is promoted on the way: the admin approving IS
    the decision D-249 otherwise asks for on Manage travellers. Refused when
    another account already is that traveller."""
    user = _u(session, user_id)
    if user is None:
        return RedirectResponse("/users?err=No+such+user", status_code=303)
    traveller = _asked_admins(session, user)
    if traveller is None or user.traveler_id is not None:
        # Left as it is: it may be a household's to answer, which isn't an admin's
        # to know (SPEC-16 §6).
        return RedirectResponse("/users?err=That+request+is+no+longer+open", status_code=303)
    try:                                           # D-289: now they are asked themself
        authn.link_traveller(session, user, traveller.id, only_unlinked=True)
    except (authn.NotLinkable, authn.TravellerTaken) as e:
        session.rollback()
        return RedirectResponse(f"/users?err={quote_plus(str(e))}", status_code=303)
    if traveller.generic:
        traveller.generic = False
        _audit(session, user, admin, "traveller_promoted", str(traveller.id))
    _answered(user)
    _audit(session, user, admin, "traveller_linked", str(traveller.id))
    session.commit()
    _notify_private(user, "linked your account to the traveller you asked for")
    return RedirectResponse(f"/users?msg=Linked+traveller+for+{quote_plus(user.username)}",
                            status_code=303)


@router.post("/users/{user_id}/traveler/dismiss")
def users_dismiss_link(user_id: str, admin: User = Depends(authn.require_admin),
                       session: Session = Depends(get_session)):
    """D-250: not that person. The request goes; the account stays unlinked."""
    user = _u(session, user_id)
    if user is None:
        return RedirectResponse("/users?err=No+such+user", status_code=303)
    if _asked_admins(session, user) is None:
        return RedirectResponse("/users?err=That+request+is+no+longer+open", status_code=303)
    _answered(user)
    _audit(session, user, admin, "link_request_dismissed")
    session.commit()
    _notify_private(user, "declined your request to be linked to a traveller")
    return RedirectResponse(f"/users?msg=Dismissed+the+request+from+{quote_plus(user.username)}",
                            status_code=303)
