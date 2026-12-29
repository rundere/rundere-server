"""Settings › Household › Managed accounts, and the sign-in link's page (SPEC-16 §4.1).

- **/settings/household/accounts/…**   what a manager does: create one, a new sign-in
                               link, off and on, sign out everywhere, clear a lost second
                               step, delete, release. Plain forms that redirect back.
- **/household/sign-in**       where the link lands (public). Its secret is after the
                               `#`, so the browser doesn't send it; it reaches the server
                               only in the body of the forms.
- **/users/household-accounts**, **/users/{id}/release**, **…/open-again**, **…/allow-sso**
                               what an admin decides: whether managers can create accounts;
                               releasing one; opening one that waits; and that somebody at
                               the sign-in provider is its person.

Web only (`confirm.web_user`), like the rest of the household. What lets somebody into
an account, or can't be undone, also takes a fresh confirmation of who is asking
(SPEC-13 §3.2): creating, a sign-in link, clearing a second step, deleting, releasing.
So the API has none of those (§9). The rules are in app/managed_accounts.py.
"""
from __future__ import annotations

import hmac
from pathlib import Path
from urllib.parse import quote_plus, urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

from app import authn, confirm, households, managed_accounts as managed, oidc, scope, second_step
from app import account_deletion as deletion
from app.config import settings
from app.confirm import web_user
from app.db import get_session
from app.household_routes import PAGE, _change, _do, _page
from app.models import User

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "review" / "templates"))
from app.icons import install as _install_icons  # noqa: E402
_install_icons(templates)

ACCOUNTS = PAGE + "/accounts"
LINK = "/household/sign-in"


def _unconfirmed(request: Request, user: User) -> RedirectResponse | None:
    """They confirm it's them, then come back to the page and ask again, as an admin
    does on Users."""
    return (None if confirm.is_fresh(request, user)
            else RedirectResponse(confirm.page_url(PAGE), status_code=303))


def _link_url(request: Request, code: str) -> str:
    """On the server's own address, unless passwords aren't used there: then on the one
    the manager is on, where they are."""
    base = settings.public_base_url
    if not base or oidc.sso_only_host(urlsplit(base).hostname):
        base = oidc.request_origin(request)
    return f"{base.rstrip('/')}{LINK}#{code}"


def _show_link(request: Request, session: Session, user: User, make, *,
               created: bool = False) -> HTMLResponse:
    """The link is shown once, in this answer: never in a redirect's address, never
    stored in the clear."""
    if (first := _unconfirmed(request, user)) is not None:
        return first
    made: list[tuple[str, str]] = []
    try:
        _do(lambda: made.append(make()))
    except managed.Refused as why:
        session.rollback()
        return RedirectResponse(f"{PAGE}?err={quote_plus(str(why))}#accounts", status_code=303)
    account = session.get(User, made[0][0])
    resp = _page(request, session, user, sign_in_link=_link_url(request, made[0][1]),
                 link_for=account.username, link_hours=managed.LINK_HOURS)
    if created:
        home = scope.household_of(session, user)
        resp.background = BackgroundTask(households.tell_sharers, account.id, home.household_id)
    return resp


@router.post(ACCOUNTS, response_class=HTMLResponse)
def account_create(request: Request, username: str = Form(""), name: str = Form(""),
                   email: str = Form(""), person: str = Form(""), user: User = Depends(web_user),
                   session: Session = Depends(get_session)):
    if person and not (person.isascii() and person.isdigit() and 0 < int(person[:12]) < 2**31):
        raise HTTPException(status_code=404, detail="not found")
    return _show_link(request, session, user, lambda: managed.create(
        session, user, request, username=username, name=name, email=email,
        person_id=int(person) if person else None), created=True)


@router.post(ACCOUNTS + "/{account_id}/link", response_class=HTMLResponse)
def account_link(request: Request, account_id: str, user: User = Depends(web_user),
                 session: Session = Depends(get_session)):
    return _show_link(request, session, user, lambda: (
        account_id, managed.make_sign_in_link(session, user, request, account_id)))


@router.post(ACCOUNTS + "/{account_id}/off")
def account_off(account_id: str, user: User = Depends(web_user),
                session: Session = Depends(get_session)):
    return _change("Turned off, and signed out everywhere", managed.turn_off, session, user,
                   account_id)


@router.post(ACCOUNTS + "/{account_id}/on")
def account_on(account_id: str, user: User = Depends(web_user),
               session: Session = Depends(get_session)):
    return _change("Turned on. They sign in with the password they had.", managed.turn_on,
                   session, user, account_id)


@router.post(ACCOUNTS + "/{account_id}/sign-out")
def account_sign_out(account_id: str, user: User = Depends(web_user),
                     session: Session = Depends(get_session)):
    return _change("Signed out everywhere", managed.sign_out, session, user, account_id)


@router.post(ACCOUNTS + "/{account_id}/clear-step")
def account_clear_step(request: Request, account_id: str, user: User = Depends(web_user),
                       session: Session = Depends(get_session)):
    return _unconfirmed(request, user) or _change(
        "Second step cleared, and signed out everywhere", managed.clear_step, session, user,
        account_id)


@router.post(ACCOUNTS + "/{account_id}/delete")
def account_delete(request: Request, account_id: str, confirm_username: str = Form(""),
                   user: User = Depends(web_user), session: Session = Depends(get_session)):
    if (first := _unconfirmed(request, user)) is not None:
        return first
    theirs = {a["id"]: a["username"] for a in managed.listed(session, user)}
    if account_id not in theirs:
        raise HTTPException(status_code=404, detail="not found")
    if not hmac.compare_digest(confirm_username.strip().encode(), theirs[account_id].encode()):
        return RedirectResponse(f"{PAGE}?err={quote_plus('Type the username to confirm.')}#accounts",
                                status_code=303)
    base = (settings.public_base_url or str(request.base_url)).rstrip("/")
    return _change(f"Locked now, and deleted in {deletion.GRACE_DAYS} days unless a manager "
                   "cancels it", managed.delete, session, user, account_id, base)


@router.post(ACCOUNTS + "/{account_id}/keep")
def account_keep(request: Request, account_id: str, user: User = Depends(web_user),
                 session: Session = Depends(get_session)):
    base = (settings.public_base_url or str(request.base_url)).rstrip("/")
    return _change("It will not be deleted", managed.keep, session, user, account_id, base)


@router.post(ACCOUNTS + "/{account_id}/release")
def account_release(request: Request, account_id: str, user: User = Depends(web_user),
                    session: Session = Depends(get_session)):
    return _unconfirmed(request, user) or _change(
        "Released. It is an ordinary member now.", managed.release, session, user, account_id)


# ------------------------------------------------------------------ whoever has the link
def _sign_in_page(request: Request, session: Session, *, code: str = "", error: str = "",
                  email: str = "", status: int = 200) -> HTMLResponse:
    account = managed.link_opens(session, request, code) if code else None
    here = authn.web_session_user(session, request)
    resp = templates.TemplateResponse(request, "managed_sign_in.html", {
        "closed": managed.closed_here(request), "error": error, "code": code if account else "",
        "username": account.username if account else "",
        "managed": bool(account and managed.managed(session, account.id)),
        # Only what was typed just now: whoever has the link may be a manager, who never
        # learns the person's address.
        "email": email, "keeps": bool(account and managed.keeps_address(account)),
        "typed": managed.typed_address(session, account) if account else None,
        "signed_in": here.username if here is not None else ""}, status_code=status)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get(LINK, response_class=HTMLResponse)
def sign_in_link_page(request: Request, session: Session = Depends(get_session)):
    """The same page for every link, right or wrong: it can't see one."""
    if not managed.available():
        raise HTTPException(status_code=404, detail="not found")
    return _sign_in_page(request, session)


@router.post(LINK, response_class=HTMLResponse)
def sign_in_link_open(request: Request, code: str = Form(""),
                      session: Session = Depends(get_session)):
    """Who it is for, and the form for a password. Uses nothing up."""
    if not managed.available():
        raise HTTPException(status_code=404, detail="not found")
    code = code.strip().rsplit("#", 1)[-1]          # the whole link, or just its secret
    if managed.link_opens(session, request, code) is None:
        return _sign_in_page(request, session, error=managed.BAD_LINK, status=400)
    return _sign_in_page(request, session, code=code)


@router.post(LINK + "/finish")
def sign_in_link_finish(request: Request, code: str = Form(""), password: str = Form(""),
                        repeat: str = Form(""), email: str = Form(""), typed: str = Form(""),
                        keep: str = Form(""), session: Session = Depends(get_session)):
    from app.second_step_routes import sign_in
    if not managed.available():
        raise HTTPException(status_code=404, detail="not found")
    if password != repeat:
        return _sign_in_page(request, session, code=code, email=email, status=400,
                             error="The passwords did not match.")
    try:
        account = managed.use_link(session, request, code, password, email=email,
                                   typed=typed == "1", keep=keep == "1")
    except managed.Refused as why:
        session.rollback()
        return _sign_in_page(request, session, code=code, email=email, error=str(why), status=400)
    # A password is only the first step: a code, or setting one up, still comes next.
    return sign_in(request, session, account, "/account?msg=" + quote_plus(
        "Password saved. Look below which email address is on your account."))


# ------------------------------------------------------------------ admin: Users
def _users(msg: str = "", err: str = "") -> RedirectResponse:
    q = f"msg={quote_plus(msg)}" if msg else f"err={quote_plus(err)}"
    return RedirectResponse(f"/users?{q}", status_code=303)


@router.post("/users/household-accounts")
def users_household_accounts(on: str = Form(""), admin: User = Depends(authn.require_admin),
                             session: Session = Depends(get_session)):
    if problem := second_step.not_proven(session, admin, need_step=False):
        return _users(err=problem)
    managed.set_server_allows(session, session.get(User, admin.id), on == "1")
    return _users(msg="Household managers can create accounts now." if on == "1"
                  else "Household managers can't create accounts any more.")


@router.post("/users/{user_id}/release")
def users_release(request: Request, user_id: str, admin: User = Depends(authn.require_admin),
                  session: Session = Depends(get_session)):
    """The one thing an admin has a say in: it gives them no view of the household, nor
    of the account."""
    if session.get(User, user_id) is None:
        raise HTTPException(status_code=404, detail="not found")
    if not confirm.is_fresh(request, admin):
        return RedirectResponse(confirm.page_url("/users"), status_code=303)
    if problem := second_step.not_proven(session, admin, need_step=False):
        return _users(err=problem)
    deletion.lock_admins(session)
    account = deletion.lock_user(session, user_id)
    if account is None or not managed.by_admin(session, user_id, admin.id):
        session.rollback()
        return _users(err="That account isn't managed by a household.")
    name, off = account.username, not account.is_active
    session.commit()
    managed.tell_released(session, [user_id])
    return _users(msg=f"Released {name}." + (" It is turned off." if off else ""))


def _admin_first(request: Request, session: Session, user_id: str, admin: User) -> RedirectResponse | None:
    """What lets somebody into an account takes an admin's own proven step (SPEC-17 §3.1)."""
    if session.get(User, user_id) is None or user_id == admin.id:
        raise HTTPException(status_code=404, detail="not found")
    if not confirm.is_fresh(request, admin):
        return RedirectResponse(confirm.page_url("/users"), status_code=303)
    if problem := second_step.not_proven(session, admin, need_step=True):
        return _users(err=problem)
    return None


@router.post("/users/{user_id}/open-again", response_class=HTMLResponse)
def users_open_again(request: Request, user_id: str, admin: User = Depends(authn.require_admin),
                     session: Session = Depends(get_session)):
    """An account that waits, and nobody else can open: a link to hand to its person, shown
    in this answer. They choose a new password and address with it."""
    if (first := _admin_first(request, session, user_id, admin)) is not None:
        return first
    if closed := managed.closed_here(request):
        return _users(err=closed)
    deletion.lock_admins(session)
    try:
        code = managed.open_again(session, user_id, session.get(User, admin.id))
    except managed.Refused as why:
        return _users(err=str(why))
    resp = templates.TemplateResponse(request, "managed_open_again.html", {
        "u": session.get(User, user_id), "link": _link_url(request, code),
        "hours": managed.LINK_HOURS})
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.post("/users/{user_id}/allow-sso")
def users_allow_sso(request: Request, user_id: str, admin: User = Depends(authn.require_admin),
                    session: Session = Depends(get_session)):
    if (first := _admin_first(request, session, user_id, admin)) is not None:
        return first
    deletion.lock_admins(session)
    try:
        managed.allow_sso(session, admin, user_id)
    except managed.Refused as why:
        return _users(err=str(why))
    return _users(msg="The next single sign-on by that username opens this account.")
