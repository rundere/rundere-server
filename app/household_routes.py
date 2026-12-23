"""Settings › Household, and where a one-time household link lands (SPEC-16).

- **/settings/household**      who is in it, and what this person can do there.
- **/settings/household/…**    the changes, each a plain form that redirects back.
- **/household/join**          the page a one-time link opens (public). The code is
                               after the `#`, so the browser doesn't send it; it
                               reaches the server only in the body of the form.

Web only (`confirm.web_user`): no API token, connected app or MCP tool joins,
leaves or changes a household. With sign-in off the pages don't exist; on a demo
server every write is refused (D-198). The rules are in app/households.py.
"""
from __future__ import annotations

from pathlib import Path
from urllib.parse import quote_plus

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from app import authn, demo, households, scope
from app.config import settings
from app.confirm import web_user
from app.db import get_session
from app.models import Household, User

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "review" / "templates"))
from app.icons import install as _install_icons  # noqa: E402
_install_icons(templates)

PAGE = "/settings/household"


def _page(request: Request, session: Session, user: User, **extra) -> HTMLResponse:
    me = scope.household_of(session, user)
    manager = scope.is_household_manager(session, user)
    resp = templates.TemplateResponse(request, "household.html", {
        "home": session.get(Household, me.household_id) if me else None,
        "me_id": user.id, "manager": manager,
        "members": households.members(session, me.household_id) if me else [],
        # Managers only: what they typed can be someone's email address.
        "waiting": households.waiting(session, me.household_id) if manager else [],
        "household_invites": households.incoming(session, user),
        "read_only": demo.read_only(), "days": households.DAYS,
        "max_name": households.MAX_NAME, "msg": "", "err": "", **extra})
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _do(what, *args) -> None:
    """Run one change, turning its refusals into answers."""
    try:
        what(*args)
    except households.NotFound:
        raise HTTPException(status_code=404, detail="not found") from None
    except households.NotManager:
        raise HTTPException(status_code=403,
                            detail="only a manager of the household can do this") from None


def _change(done: str, what, *args) -> RedirectResponse:
    try:
        _do(what, *args)
    except households.Refused as why:
        return RedirectResponse(f"{PAGE}?err={quote_plus(str(why))}", status_code=303)
    return RedirectResponse(f"{PAGE}?msg={quote_plus(done)}", status_code=303)


@router.get(PAGE, response_class=HTMLResponse)
def household_page(request: Request, msg: str = "", err: str = "",
                   user: User = Depends(web_user), session: Session = Depends(get_session)):
    return _page(request, session, user, msg=msg, err=err)


@router.post(PAGE + "/create")
def household_create(name: str = Form(""), user: User = Depends(web_user),
                     session: Session = Depends(get_session)):
    return _change("Household created", households.create, session, user, name)


@router.post(PAGE + "/rename")
def household_rename(name: str = Form(""), user: User = Depends(web_user),
                     session: Session = Depends(get_session)):
    return _change("Name saved", households.rename, session, user, name)


@router.post(PAGE + "/invite")
def household_invite(who: str = Form(""), user: User = Depends(web_user),
                     session: Session = Depends(get_session)):
    return _change("Invitation saved. It shows as waiting until they join or it ends.",
                   households.invite, session, user, who)


@router.post(PAGE + "/link", response_class=HTMLResponse)
def household_link(request: Request, user: User = Depends(web_user),
                   session: Session = Depends(get_session)):
    """Make a one-time link. It is shown once, in this response: never in a
    redirect's address, never stored in the clear."""
    made: list[str] = []
    try:
        _do(lambda: made.append(households.make_link(session, user)))
    except households.Refused as why:
        return RedirectResponse(f"{PAGE}?err={quote_plus(str(why))}", status_code=303)
    base = (settings.public_base_url or str(request.base_url)).rstrip("/")
    return _page(request, session, user, link=f"{base}/household/join#{made[0]}")


@router.post(PAGE + "/invites/{invite_id}/cancel")
def household_cancel_invite(invite_id: str, user: User = Depends(web_user),
                            session: Session = Depends(get_session)):
    return _change("Invitation cancelled", households.cancel_invite, session, user, invite_id)


@router.post(PAGE + "/members/{member_id}/manager")
def household_name_manager(member_id: str, user: User = Depends(web_user),
                           session: Session = Depends(get_session)):
    return _change("They are a manager now", households.name_manager, session, user, member_id)


@router.post(PAGE + "/members/{member_id}/remove")
def household_remove(member_id: str, user: User = Depends(web_user),
                     session: Session = Depends(get_session)):
    return _change("Removed from the household", households.remove, session, user, member_id)


@router.post(PAGE + "/step-down")
def household_step_down(user: User = Depends(web_user), session: Session = Depends(get_session)):
    return _change("You are a member now", households.step_down, session, user)


@router.post(PAGE + "/leave")
def household_leave(user: User = Depends(web_user), session: Session = Depends(get_session)):
    return _change("You left the household", households.leave, session, user)


@router.post(PAGE + "/close")
def household_close(user: User = Depends(web_user), session: Session = Depends(get_session)):
    return _change("Household closed", households.close, session, user)


# ------------------------------------------------------------------ the other person
@router.post(PAGE + "/invitations/{invite_id}/accept")
def household_accept(invite_id: str, user: User = Depends(web_user),
                     session: Session = Depends(get_session)):
    return _change("You joined the household", households.accept, session, user, invite_id)


@router.post(PAGE + "/invitations/{invite_id}/decline")
def household_decline(invite_id: str, user: User = Depends(web_user),
                      session: Session = Depends(get_session)):
    return _change("Invitation declined", households.decline, session, user, invite_id)


@router.get("/household/join", response_class=HTMLResponse)
def household_join_page(request: Request, session: Session = Depends(get_session)):
    """The same page for every code, right or wrong: it can't see one."""
    if not settings.auth_required:
        raise HTTPException(status_code=404, detail="not found")
    from app.authn_routes import _login_options
    user = authn.resolve_user(session, request)
    return templates.TemplateResponse(request, "household_join.html", {
        "signed_in": user is not None, "username": user.username if user else "",
        "registration_open": _login_options(request)["registration_open"]})


@router.get(PAGE + "/claim")
def household_claim_again(user: User = Depends(web_user)):
    """A new account is asked a question or two before its first request goes
    through, and comes back here with a GET. The browser still has the code."""
    return RedirectResponse("/household/join", status_code=303)


@router.post(PAGE + "/claim")
def household_claim(code: str = Form(""), user: User = Depends(web_user),
                    session: Session = Depends(get_session)):
    return _change("Here is your invitation", households.claim, session, user, code)
