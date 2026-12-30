"""The second step at sign-in: its pages (SPEC-17, D-287; app/second_step.py).

- **/second-step**               the code, after the password (or the identity
                                 provider, or the proxy) was right.
- **/second-step/setup**         setting one up before anything else opens, where
                                 it is required. Takes the half-signed-in cookie
                                 AND the one-time link.
- **/second-step/link**          where that link lands. The secret is after the
                                 `#`, so the page's script (or the person) puts it
                                 in the form.
- **/second-step/password**      choosing your own, when someone else chose the
                                 one you signed in with (§4.2).
- **/account/second-step**       your own: turn it on, replace it, new recovery
                                 codes, remove it. Web only, behind a fresh
                                 confirmation (app/confirm.py).
- **/users/security/…**          an admin requires one from everyone; clears a
                                 lost one; hands over a setup link.

`sign_in` is the one place a browser session starts, so each way in (password,
SSO, proxy, first-run setup, registration) gets the same second step.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, quote_plus

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from app import access_review, authn, confirm, households, scope, secretbox, second_step
from app.authn_routes import _safe_next
from app.config import settings
from app.db import get_session
from app.models import User

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "review" / "templates"))
from app.icons import install as _install_icons  # noqa: E402
_install_icons(templates)

ACCOUNT = "/account/second-step"


def _page(request: Request, name: str, ctx: dict, status: int = 200):
    """Keys, recovery codes and links are on these pages: none is ever stored
    by the browser or a proxy."""
    resp = templates.TemplateResponse(request, name, ctx, status_code=status)
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _to(path: str, nxt: str | None = None) -> RedirectResponse:
    query = f"?next={quote(_safe_next(nxt), safe='')}" if nxt is not None else ""
    return RedirectResponse(path + query, status_code=303)


# --------------------------------------------------------------------------- starting a session
def _open_session(response, session: Session, user: User, passed: bool):
    """The only place a session starts. Someone who hasn't chosen their own
    password yet gets a cookie for that page instead (§4.2)."""
    if authn.must_choose_password(user):
        second_step.start(session, user, choose_password=True, passed=passed)[1](response)
        return response
    user.last_login_at = datetime.now(timezone.utc)
    session.commit()
    authn.set_session_cookie(response, authn.issue_web_token(user, mfa=passed))
    return response


def _onward(user: User, nxt: str) -> str:
    """Where to go once the steps are done: a password of their own first, if
    someone else chose the one they have."""
    nxt = _safe_next(nxt)
    if authn.must_choose_password(user):
        return f"/second-step/password?next={quote(nxt, safe='')}"
    return nxt


def _reviewing(session: Session, user: User, nxt: str) -> str:
    """By way of the page that lists what can reach their trips, when their first
    second step was just set up and there is something on it (§3.2)."""
    nxt = _safe_next(nxt)
    if not access_review.due(session, user):
        return nxt
    return f"{access_review.PATH}?next={quote(nxt, safe='')}"


def _link_sso(session: Session, user: User, sso: dict | None):
    """What this SSO sign-in changes on the account, now that it is complete
    (§5). Returns a page when the account was linked elsewhere meanwhile."""
    if sso:
        try:
            authn.link_oidc_user(session, user, sub=sso["s"], email=sso["e"], is_admin=sso["a"])
        except authn.SSOLinkConflict:
            return RedirectResponse(
                f"/login?error={quote('SSO: username linked to another SSO account')}",
                status_code=303)
    return None


def sign_in(request: Request, session: Session, user: User, nxt: str, *,
            passed: bool = False, turn_on: bool = False, landing=None, sso: dict | None = None):
    """The first step was right. Start the web session, or go to the second step
    when one is still needed. `passed`: this sign-in already included one.
    `landing`: a page to show instead of `nxt` when the session starts now.
    `sso`: what this SSO sign-in changes on the account, once it is complete."""
    if scope.looked_after(session, user)[1]:
        # Made, or last opened, with only a manager's password (§3.2). Said only once the
        # first step was right.
        return _held_page(request, session, "managed", user)
    if sso and user.external_subject != f"oidc:{sso['s']}":
        # The first SSO sign-in to an account that was already here: only the
        # username matched, so the provider's second step says nothing about
        # who the account belongs to. Its own is asked for (§5).
        passed = False
    if second_step.passes(session, user, passed) and not turn_on:
        if (failed := _link_sso(session, user, sso)) is not None:
            return failed
        # `passed` with nothing asked here: their provider vouches for it (§3.2).
        if passed and landing is None and access_review.first_vouched(session, user):
            nxt = f"{access_review.PATH}?next={quote(_safe_next(nxt), safe='')}"
        return _open_session(RedirectResponse(_onward(user, nxt), status_code=303)
                             if landing is None else landing, session, user, passed)
    fresh = user.just_created
    purpose, set_cookie = second_step.start(session, user, fresh=fresh, turn_on=turn_on,
                                            nxt=_safe_next(nxt), sso=sso)
    if purpose == second_step.CODE:
        resp = _to("/second-step", nxt)
    else:
        if (not fresh and not _link_here(request, session, user)
                and not second_step.link_waiting(session, user)):
            # One already on its way still works: signing in twice doesn't end it.
            second_step.email_link(session, user)
        resp = _to("/second-step/setup", nxt)
    set_cookie(resp)
    return resp


def _link_here(request: Request, session: Session, user: User) -> str | None:
    """This browser opened `user`'s own setup link, and it still works."""
    opaque = request.cookies.get(second_step.LINK_COOKIE)
    owner = second_step.link_user(session, opaque)
    return opaque if owner is not None and owner.id == user.id else None


# --------------------------------------------------------------------------- the code
def _code_page(request: Request, nxt: str, user: User, error: str = "", status: int = 200):
    return _page(request, "second_step.html", {"next": _safe_next(nxt), "error": error,
                                               "helps": authn.who_helps(user)}, status)


def _held_page(request: Request, session: Session, why: str, user: User):
    """The password was right, but somebody else has to say it's them (§3.1): an admin, or
    for a managed account its managers, by a new sign-in link."""
    return _page(request, "second_step_held.html", {
        "why": why, "managed": scope.looked_after(session, user)[0]}, 403)


@router.get("/second-step", response_class=HTMLResponse)
def code_page(request: Request, next: str = "/", session: Session = Depends(get_session)):
    who = second_step.pending(request, session)
    if who is None:
        return _to("/login", next)
    if who[1].get("pu") == second_step.SETUP:
        return _to("/second-step/setup", next)
    if who[1].get("pu") == second_step.PASSWORD:
        return _to("/second-step/password", next)
    if why := second_step.held(session, who[0]):
        return _held_page(request, session, why, who[0])
    return _code_page(request, next, who[0])


@router.post("/second-step")
def code_submit(request: Request, code: str = Form(""), next: str = Form("/"),
                session: Session = Depends(get_session)):
    who = second_step.pending(request, session)
    if who is None or who[1].get("pu") != second_step.CODE:
        return _to("/login", next)
    user, claims = who
    if why := second_step.held(session, user):
        return _held_page(request, session, why, user)
    ok = second_step.try_code(request, session, user, code)
    if ok is None:
        return _code_page(request, next, user, second_step.TOO_MANY, 429)
    if not ok:
        return _code_page(request, next, user, "That code didn't work. Wait for the next one and "
                                         "try again.", 401)
    if (failed := _link_sso(session, user, claims.get("sso"))) is not None:
        second_step.clear_cookies(failed)
        return failed
    resp = RedirectResponse(_onward(user, next), status_code=303)
    second_step.clear_cookies(resp)
    if not second_step.is_recovery_code(code):
        second_step.remember_browser(request, resp, session, user)
    return _open_session(resp, session, user, True)


# --------------------------------------------------------------------------- a password of your own
def _password_page(request: Request, user: User, nxt: str, error: str = "", status: int = 200):
    return _page(request, "second_step_password.html", {
        "u": user, "next": _safe_next(nxt), "error": error}, status)


def _choosing(request: Request, session: Session):
    who = second_step.pending(request, session)
    return who if who is not None and who[1].get("pu") == second_step.PASSWORD else None


@router.get("/second-step/password", response_class=HTMLResponse)
def password_page(request: Request, next: str = "/", session: Session = Depends(get_session)):
    who = _choosing(request, session)
    return _password_page(request, who[0], next) if who else _to("/login", next)


@router.post("/second-step/password")
def password_submit(request: Request, password: str = Form(""), confirm: str = Form(""),
                    next: str = Form("/"), session: Session = Depends(get_session)):
    """Whoever chose the first password knows it (D-211), so nothing opens until
    its owner has chosen another."""
    who = _choosing(request, session)
    if who is None:
        return _to("/login", next)
    user, claims = who
    if not password or password != confirm:
        return _password_page(request, user, next, "The passwords did not match.", 400)
    if authn.verify_password(password, user.password_hash):
        return _password_page(request, user, next, "That's the password you were given. Choose "
                                                   "one only you know.", 400)
    passed = claims.get("mf") is True
    authn.set_own_password(session, user, password)
    if not second_step.passes(session, user, passed):         # required in the meantime
        return _to("/login", next)
    resp = RedirectResponse(_safe_next(next), status_code=303)
    second_step.clear_cookies(resp)
    return _open_session(resp, session, user, passed)


# --------------------------------------------------------------------------- setting it up before anything opens
def _setting_up(request: Request, session: Session):
    """(user, claims, link) for someone half signed in who has to set one up.
    `link` is None while the one-time link hasn't been opened in this browser,
    and "" when none is needed: this very request chain made the account."""
    who = second_step.pending(request, session)
    if who is None or who[1].get("pu") != second_step.SETUP:
        return None
    user, claims = who
    return user, claims, ("" if claims.get("fr") else _link_here(request, session, user))


def _setup_page(request: Request, session: Session, user: User, nxt: str, link, *,
                error: str = "",                key: dict | None = None, status: int = 200):
    return _page(request, "second_step_setup.html", {
        "u": user, "next": _safe_next(nxt), "error": error, "key": key,
        "managed": scope.looked_after(session, user)[0],
        "link_ok": link is not None, "emailed": second_step.link_reaches(user),
        "held": link is None and second_step.held(session, user),
        "key_problem": secretbox.problem()}, status)


@router.get("/second-step/setup", response_class=HTMLResponse)
def setup_page(request: Request, next: str = "/", session: Session = Depends(get_session)):
    found = _setting_up(request, session)
    if found is None:
        return _to("/login", next)
    return _setup_page(request, session, found[0], next, found[2])


@router.post("/second-step/setup/link")
def setup_send_link(request: Request, next: str = Form("/"),
                    session: Session = Depends(get_session)):
    """Send the setup link again."""
    found = _setting_up(request, session)
    if found is None:
        return _to("/login", next)
    sent = second_step.email_link(session, found[0]) if found[2] is None else "sent"
    error = {"recent": "We've sent a few already. Check your inbox and spam folder, or try "
                       "again in a quarter of an hour.",
             "failed": "The email couldn't be sent. Ask whoever runs this server.",
             "none": "", "held": ""}.get(sent, "")
    if error:
        return _setup_page(request, session, found[0], next, found[2], error=error, status=400)
    return _to("/second-step/setup", next)


@router.post("/second-step/setup/key", response_class=HTMLResponse)
def setup_key(request: Request, next: str = Form("/"), session: Session = Depends(get_session)):
    """Make a key and show it, once."""
    found = _setting_up(request, session)
    if found is None:
        return _to("/login", next)
    user, _, link = found
    if link is None or not secretbox.available():
        return _setup_page(request, session, user, next, link, status=403)
    return _setup_page(request, session, user, next, link, key=second_step.begin(session, user))


@router.post("/second-step/setup")
def setup_finish(request: Request, code: str = Form(""), next: str = Form("/"),
                 session: Session = Depends(get_session)):
    found = _setting_up(request, session)
    if found is None:
        return _to("/login", next)
    user, claims, link = found
    if link is None:
        return _setup_page(request, session, user, next, link, status=403)
    codes = second_step.finish(session, user, code, replacing=False, link=link or None,
                               proven=bool(claims.get("fr")))
    if codes is None:
        return _setup_page(request, session, user, next, link, error=_WRONG_FIRST, status=400)
    if claims.get("on") and user.is_admin:
        # The first admin asked for it on /setup; theirs works now (§3).
        second_step.turn_on(session, user)
    if (failed := _link_sso(session, user, claims.get("sso"))) is not None:
        second_step.clear_cookies(failed)
        return failed
    resp = _codes_page(request, codes, _onward(user, _reviewing(session, user, next)))
    second_step.clear_cookies(resp)
    second_step.remember_browser(request, resp, session, user)
    return _open_session(resp, session, user, True)


_WRONG_FIRST = ("That code didn't match. Check your phone's clock is set automatically, remove "
                "the entry from the app and start again with a new key.")


def _codes_page(request: Request, codes: list[str], nxt: str):
    return _page(request, "second_step_codes.html", {"codes": codes, "next": nxt})


# --------------------------------------------------------------------------- the one-time link
def _link_page(request: Request, error: str = "", status: int = 200):
    return _page(request, "second_step_link.html", {"error": error}, status)


@router.get("/second-step/link", response_class=HTMLResponse)
def link_page(request: Request):
    return _link_page(request)


@router.post("/second-step/link")
def link_open(request: Request, link: str = Form(""), session: Session = Depends(get_session)):
    """Remember, in this browser only, that the link was opened. It signs nobody
    in: setting up still takes the password."""
    link = link.strip().rsplit("#", 1)[-1]          # the whole link, or just its secret
    owner = second_step.link_user(session, link)
    if owner is None:
        return _link_page(request, "That link has been used or has expired. Sign in to get a "
                                   "new one.", 400)
    who = second_step.pending(request, session)
    signed_in = authn.resolve_user(session, request)
    if who is not None and who[0].id == owner.id:
        # Back to where they were going: an app's first sign-in ends in the app.
        resp = _to("/second-step/setup", who[1].get("nx") or "/")
    elif signed_in is not None and signed_in.id == owner.id:
        resp = _to(ACCOUNT)
    else:
        resp = _to("/login")
    resp.set_cookie(second_step.LINK_COOKIE, link, max_age=second_step.LINK_EMAILED,
                    httponly=True, secure=settings.auth_cookie_secure, samesite="lax", path="/")
    return resp


# --------------------------------------------------------------------------- your own, under Account
def _available() -> None:
    from app import demo
    if demo.enabled():
        raise HTTPException(status_code=404, detail="not found")


def _own_page(request: Request, session: Session, user: User, *, error: str = "",
              msg: str = "", key: dict | None = None, status: int = 200):
    on = second_step.enrolled(session, user)
    return _page(request, "account_second_step.html", {
        "u": user, "on": on, "left": second_step.recovery_left(session, user) if on else 0,
        "required": second_step.required(session), "key": key, "error": error, "msg": msg,
        "needs_link": not on and second_step.link_reaches(user)
        and not _link_here(request, session, user),
        "confirmed": confirm.is_fresh(request, user),
        "key_problem": secretbox.problem()}, status)


@router.get("/account/second-step", response_class=HTMLResponse)
def own_page(request: Request, user: User = Depends(confirm.web_user),
             session: Session = Depends(get_session)):
    _available()
    return _own_page(request, session, user)


def _confirmed(request: Request, session: Session, user: User) -> User | None:
    """The person, attached to this session, once they have confirmed it's them."""
    _available()
    return session.get(User, user.id) if confirm.is_fresh(request, user) else None


@router.post("/account/second-step/link")
def own_link(request: Request, user: User = Depends(confirm.web_user),
             session: Session = Depends(get_session)):
    """Someone with only the password could otherwise sign in and get there
    first, before the server asks everyone for a second step (§4)."""
    person = _confirmed(request, session, user)
    if person is None:
        return RedirectResponse(confirm.page_url(ACCOUNT), status_code=303)
    if second_step.enrolled(session, person):
        return _to(ACCOUNT)
    sent = second_step.email_link(session, person)
    if sent == "failed":
        return _own_page(request, session, person, error="The email couldn't be sent.", status=400)
    return _own_page(request, session, person, msg=(
        "We've emailed you a link. Open it in this browser to go on." if sent == "sent" else
        "We've sent a few links already. Check your inbox and spam folder."))


@router.post("/account/second-step/key", response_class=HTMLResponse)
def own_key(request: Request, user: User = Depends(confirm.web_user),
            session: Session = Depends(get_session)):
    person = _confirmed(request, session, user)
    if person is None:
        return RedirectResponse(confirm.page_url(ACCOUNT), status_code=303)
    if not secretbox.available() or _own_link(request, session, person) is None:
        return _own_page(request, session, person, status=403)
    return _own_page(request, session, person, key=second_step.begin(session, person))


def _own_link(request: Request, session: Session, person: User) -> str | None:
    """As `_setting_up`: None = the emailed link is still to be opened. Replacing
    one takes a code (the fresh confirmation), so no link."""
    if second_step.enrolled(session, person) or not second_step.link_reaches(person):
        return ""
    return _link_here(request, session, person)


@router.post("/account/second-step")
def own_finish(request: Request, code: str = Form(""), user: User = Depends(confirm.web_user),
               session: Session = Depends(get_session)):
    proven = second_step.proven_session(session, user, user.passed_second_step)
    person = _confirmed(request, session, user)
    if person is None:
        return RedirectResponse(confirm.page_url(ACCOUNT), status_code=303)
    link = _own_link(request, session, person)
    if link is None:
        return _own_page(request, session, person, status=403)
    codes = second_step.finish(session, person, code, link=link or None, proven=proven,
                               replacing=second_step.enrolled(session, person))
    if codes is None:
        return _own_page(request, session, person, error=_WRONG_FIRST, status=400)
    # Every session ended, this one too; the browser that did it gets a new one.
    resp = _codes_page(request, codes, _reviewing(session, person, ACCOUNT))
    authn.set_session_cookie(resp, authn.issue_web_token(person, mfa=True))
    second_step.clear_cookies(resp)
    second_step.remember_browser(request, resp, session, person)
    confirm.clear(resp)
    return resp


@router.post("/account/second-step/codes", response_class=HTMLResponse)
def own_codes(request: Request, code: str = Form(""), user: User = Depends(confirm.web_user),
              session: Session = Depends(get_session)):
    person = _confirmed(request, session, user)
    if person is None:
        return RedirectResponse(confirm.page_url(ACCOUNT), status_code=303)
    if not second_step.enrolled(session, person):
        return _to(ACCOUNT)
    # A code of its own, from the app: the confirmation may be ten minutes old,
    # and a recovery code would make ten more out of one.
    ok = (False if second_step.is_recovery_code(code)
          else second_step.try_code(request, session, person, code))
    if not ok:
        return _own_page(request, session, person, status=429 if ok is None else 400, error=(
            second_step.TOO_MANY if ok is None else
            "That code didn't work. Wait for the next one in your authenticator app and try again."))
    codes = second_step.new_recovery_codes(session, person)
    if codes is None:
        return _own_page(request, session, person, status=429, error=(
            "You've made new recovery codes three times today. The last ones still work."))
    return _codes_page(request, codes, ACCOUNT)


@router.post("/account/second-step/remove")
def own_remove(request: Request, user: User = Depends(confirm.web_user),
               session: Session = Depends(get_session)):
    person = _confirmed(request, session, user)
    if person is None:
        return RedirectResponse(confirm.page_url(ACCOUNT), status_code=303)
    if second_step.required(session):
        return _own_page(request, session, person, status=400, error=(
            "This server requires a second step. You can replace yours, not remove it."))
    # Asked before it goes: without its row, a session that had only passed an
    # unproven one would look like one a provider vouched for (§3.1).
    proven = second_step.proven_session(session, person, user.passed_second_step)
    second_step.clear(session, person, actor=person)
    resp = RedirectResponse(f"/account?msg={quote_plus('Second step removed')}", status_code=303)
    authn.set_session_cookie(resp, authn.issue_web_token(person, mfa=proven))
    confirm.clear(resp)
    return resp


# --------------------------------------------------------------------------- what can reach your trips (§3.2)
def _access_page(request: Request, session: Session, user: User, nxt: str, *, passed: bool,
                 msg: str = "", error: str = "", status: int = 200):
    rows = access_review.items(session, user)
    return _page(request, "access_review.html", {
        "u": user, "items": rows, "seen": access_review.seen(rows), "next": _safe_next(nxt),
        "home": access_review.household(session, user), "due": access_review.due(session, user, passed),
        "can_finish": second_step.proven_session(session, user, passed),
        "msg": msg, "error": error}, status)


@router.get(access_review.PATH, response_class=HTMLResponse)
def access_page(request: Request, next: str = ACCOUNT, user: User = Depends(confirm.web_user),
                session: Session = Depends(get_session)):
    _available()
    return _access_page(request, session, session.get(User, user.id), next,
                        passed=user.passed_second_step)


@router.post(access_review.PATH)
def access_submit(request: Request, next: str = Form(ACCOUNT), seen: str = Form(""),
                  remove: str = Form(""), done: str = Form(""), end: list[str] = Form([]),
                  user: User = Depends(confirm.web_user), session: Session = Depends(get_session)):
    """Remove one thing, or say that the rest is all right."""
    _available()
    person, passed = session.get(User, user.id), user.passed_second_step
    if remove:
        if (remove.startswith(("manager:", "person:", "login:", "account:"))
                and not second_step.proven_session(session, person, passed)):
            return _access_page(request, session, person, next, passed=passed, status=403,
                                error="Sign in with your second step to do this.")
        try:
            gone = access_review.remove(session, person, remove)
        except (households.NotFound, households.NotManager):       # changed meanwhile
            session.rollback()
            gone = False
        except households.Refused as why:
            session.rollback()
            return _access_page(request, session, person, next, passed=passed, status=409,
                                error=str(why))
        return _access_page(request, session, person, next, passed=passed,
                            msg="Removed." if gone else "That was already gone.")
    if not done:                                   # Enter in a tick box, say
        return _access_page(request, session, person, next, passed=passed)
    if not second_step.proven_session(session, person, passed):
        # With only the password, a thief could wave through what they made themselves.
        return _access_page(request, session, person, next, passed=passed, status=403,
                            error="Sign in with your second step to do this.")
    try:
        finished = access_review.finish(session, person, shown=seen, end_tokens=end)
    except (households.NotFound, households.NotManager):   # between the list and the answers
        session.rollback()
        return _access_page(request, session, person, next, passed=passed, status=409,
                            error="Something changed meanwhile. Look again.")
    if not finished:
        return _access_page(request, session, person, next, passed=passed, status=409,
                            error="Something changed since you opened the page. Look again.")
    return RedirectResponse(_safe_next(next), status_code=303)


# --------------------------------------------------------------------------- admin: Users › Sign-in security
def _users(msg: str = "", err: str = "") -> RedirectResponse:
    q = f"msg={quote_plus(msg)}" if msg else f"err={quote_plus(err)}"
    return RedirectResponse(f"/users?{q}", status_code=303)


def _confirm_first() -> RedirectResponse:
    """As for deleting an account: the admin confirms, then asks again."""
    return RedirectResponse(confirm.page_url("/users"), status_code=303)


@router.post("/users/security/require")
def security_require(request: Request, keep_tokens: str = Form(""), seen: str = Form(""),
                     admin: User = Depends(authn.require_admin),
                     session: Session = Depends(get_session)):
    if second_step.required(session):
        return _users(msg="A second step is already required.")
    if not secretbox.available():
        return _users(err=f"{secretbox.problem()} The codes' secrets are stored encrypted.")
    if problem := second_step.not_proven(session, admin, need_step=True):
        return _users(err=problem)
    if seen != second_step.seen_recent(session, admin):
        return _users(err="Accounts were added or changed since you opened the page. Look through "
                          "the list again.")
    second_step.turn_on(session, session.get(User, admin.id), keep_tokens=keep_tokens == "1")
    return _users(msg="Everyone now needs a second step to sign in.")


@router.post("/users/security/stop")
def security_stop(request: Request, admin: User = Depends(authn.require_admin),
                  session: Session = Depends(get_session)):
    if settings.mfa_required:
        return _users(err="TX_MFA_REQUIRED is set for this server, so it can't be turned off here.")
    if not second_step.required(session):
        return _users(msg="A second step isn't required.")
    if not confirm.is_fresh(request, admin):
        return _confirm_first()
    if confirm.method(admin) == confirm.PROXY and not confirm.used_own_step(request, admin):
        # Typing a username proves nothing, and the proxy can't be asked again.
        return _users(err="Turning this off takes a code. Set up your own second step under "
                          "Account, then confirm with it.")
    second_step.turn_off(session, session.get(User, admin.id))
    return _users(msg="A second step is no longer required.")


@router.post("/users/security/revoke-tokens")
def security_revoke_tokens(admin: User = Depends(authn.require_admin),
                           session: Session = Depends(get_session)):
    """End the personal tokens that were kept when it was turned on."""
    n = second_step.revoke_open_tokens(session) if second_step.required(session) else 0
    second_step.audit(session, admin, "mfa_tokens_ended", admin, str(n))
    session.commit()
    return _users(msg=f"{n} API token(s) revoked.")


@router.post("/users/security/remind")
def security_remind(admin: User = Depends(authn.require_admin),
                    session: Session = Depends(get_session)):
    """Email those who haven't set one up: until they do, their mailbox can."""
    n = second_step.remind(session)
    second_step.audit(session, admin, "mfa_reminded", admin, str(n))
    session.commit()
    return _users(msg=f"{n} reminder(s) sent. Each person gets at most one a day.")


@router.post("/users/security/dismiss")
def security_dismiss(admin: User = Depends(authn.require_admin),
                     session: Session = Depends(get_session)):
    second_step.dismiss_notice(session, admin)
    return _users(msg="You can still require a second step here at any time.")


def _someone_else(session: Session, user_id: str, admin: User) -> User:
    target = session.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="not found")
    if target.id == admin.id:
        raise HTTPException(status_code=400, detail="look after your own second step under Account")
    return target


CHANGED = "This account changed since you opened the page. Look at it again first."


def changed_since(session: Session, target: User, seen: str) -> bool:
    """Lock the account and compare it with what the admin was shown. Until the
    caller commits, nothing about it changes."""
    second_step.lock(session, target)
    if seen == second_step.seen(session, target):
        return False
    session.rollback()
    return True


def _knows_password(session: Session, target: User) -> RedirectResponse | None:
    """With a password an admin chose, doing any of this would let that admin
    sign in as the person (D-211). A password of their own ends it."""
    if not second_step.admin_may_know_password(target):
        return None
    reset = second_step.link_reaches(target) and not second_step.email_doubted(target)
    return _users(err=(
        f"An admin may know {target.username}'s password, so this could let an admin sign in as "
        "them. " + ("Send them a reset link first: once they have chosen their own, try again."
                    if reset else "Whoever runs the server can do it on the command line "
                                  "(python -m app.cli).")))


@router.post("/users/{user_id}/second-step/confirm")
def users_vouch(request: Request, user_id: str, seen: str = Form(""), admin: User = Depends(authn.require_admin),
                session: Session = Depends(get_session)):
    """“This is them” (§3.1): the admin has asked the person."""
    target = _someone_else(session, user_id, admin)
    if not confirm.is_fresh(request, admin):
        return _confirm_first()
    if problem := second_step.not_proven(session, admin, need_step=True):
        return _users(err=problem)
    if changed_since(session, target, seen):
        return _users(err=CHANGED)
    if (refused := _knows_password(session, target)) is not None:
        return refused
    if not second_step.vouch(session, target, actor=admin):
        return _users(err=f"{target.username} doesn't need confirming.")
    return _users(msg=f"Confirmed {target.username}")


@router.post("/users/{user_id}/second-step/clear")
def users_clear(request: Request, user_id: str, seen: str = Form(""), admin: User = Depends(authn.require_admin),
                session: Session = Depends(get_session)):
    """A lost phone and no recovery codes (§4.1)."""
    target = _someone_else(session, user_id, admin)
    if not confirm.is_fresh(request, admin):
        return _confirm_first()
    if problem := second_step.not_proven(session, admin, need_step=False):
        return _users(err=problem)
    if changed_since(session, target, seen):
        return _users(err=CHANGED)
    if (refused := _knows_password(session, target)) is not None:
        return refused
    if not second_step.clear(session, target, actor=admin):
        return _users(err=f"{target.username} has no second step.")
    return _users(msg=f"{target.username}'s second step was cleared. They were signed out"
                      + (" and told by email." if second_step.link_reaches(target) else "."))


@router.post("/users/{user_id}/second-step/link", response_class=HTMLResponse)
def users_setup_link(request: Request, user_id: str, seen: str = Form(""),
                     admin: User = Depends(authn.require_admin),
                     session: Session = Depends(get_session)):
    """Hand over a setup link, only to someone no email reaches, or whose address
    may not be theirs (§3.1, §4). It is shown in this answer, never in an address,
    and doesn't replace their password."""
    from app.accounts_routes import _base_url
    target = _someone_else(session, user_id, admin)
    if problem := second_step.not_proven(session, admin, need_step=True):
        return _users(err=problem)          # what it sets up counts as proven
    if changed_since(session, target, seen):
        return _users(err=CHANGED)
    if second_step.enrolled(session, target):
        return _users(err=f"{target.username} already has a second step.")
    if (refused := _knows_password(session, target)) is not None:
        return refused
    if second_step.link_reaches(target) and not second_step.email_doubted(target):
        return _users(err=f"{target.username} is emailed their link when they sign in.")
    opaque = second_step.make_link(session, target, second_step.LINK_HANDED, proven=True)
    second_step.audit(session, target, "mfa_link_shown", admin)
    session.commit()
    return _page(request, "second_step_handover.html", {
        "u": target, "link": second_step.link_url(_base_url(request), opaque),
        "hours": second_step.LINK_HANDED // 3600})


@router.post("/users/{user_id}/password-sign-in")
def users_password_sign_in(request: Request, user_id: str, seen: str = Form(""),
                           admin: User = Depends(authn.require_admin),
                           session: Session = Depends(get_session)):
    """Turn the Run·dere password of an account that has moved to SSO back on,
    in case the provider is lost, or off again (§5)."""
    from app.accounts_routes import _notify_private
    target = session.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="not found")
    if not confirm.is_fresh(request, admin):
        return _confirm_first()
    if problem := second_step.not_proven(session, admin, need_step=False):
        return _users(err=problem)
    if changed_since(session, target, seen):
        return _users(err=CHANGED)
    if target.auth_source == "oidc" and target.password_hash:
        if target.password_chosen_by:            # an admin's own password, back on (D-211)
            return _users(err=f"An admin may know {target.username}'s old password. Whoever runs "
                              "the server can set a new one: python -m app.cli set-password.")
        target.auth_source, target.password_kept = "local", True
        action, said = "password_sign_in_on", "turned password sign-in back on"
    elif target.password_kept and (target.external_subject or "").startswith("oidc:"):
        target.auth_source, target.password_kept = "oidc", False
        action, said = "password_sign_in_off", "turned password sign-in off"
    else:
        return _users(err=f"{target.username} hasn't moved from a password to single sign-on.")
    second_step.audit(session, target, action, admin)
    session.commit()
    _notify_private(target, said)
    return _users(msg=f"Updated {target.username}")
