"""Settings › Household, and where a one-time household link lands (SPEC-16).

- **/settings/household**      who is in it, and what this person can do there.
- **/settings/household/…**    the changes, each a plain form that redirects back.
- **/household/join**          the page a one-time link opens (public). The code is
                               after the `#`, so the browser doesn't send it; it
                               reaches the server only in the body of the form.

Web only (`confirm.web_user`): no API token, connected app or MCP tool joins,
leaves or changes a household, or answers for a child who gets a login. Only its
people without a login are also in the API (/api/v1/me/household/people, §9). With sign-in off the pages don't exist; on a demo
server every write is refused (D-198). The rules are in app/households.py.
"""
from __future__ import annotations

from pathlib import Path
from typing import Annotated
from urllib.parse import quote_plus

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi import Path as PathParam
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import Field
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

from app import (authn, confirm, demo, household_sharing, households, managed_accounts, scope,
                 second_step)
from app import account_deletion as deletion
from app.config import settings
from app.confirm import web_user
from app.db import get_session
from app.email import send_email
from app.models import Household, TravelerIdentity, User

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "review" / "templates"))
from app.icons import install as _install_icons  # noqa: E402
_install_icons(templates)

PAGE = "/settings/household"
PersonId = Annotated[int, PathParam(ge=1, le=2**31 - 1)]
CopyIds = Annotated[list[Annotated[int, Field(ge=1, le=2**31 - 1)]], Form()]


def _page(request: Request, session: Session, user: User, **extra) -> HTMLResponse:
    me = scope.household_of(session, user)
    manager = scope.is_household_manager(session, user)
    i_wait = me is not None and households.waits(session, me)
    members = households.members(session, me.household_id) if me else []
    nobody = me is not None and not any(m["manager"] and not m["waits"] for m in members)
    resp = templates.TemplateResponse(request, "household.html", {
        "home": session.get(Household, me.household_id) if me else None,
        "me_id": user.id, "manager": manager,
        # The role alone: they can step down, or leave, also while they wait.
        "is_manager": me is not None and me.role == households.MANAGER,
        "i_wait": i_wait, "nobody_manages": nobody, "members": members,
        # Else only whoever runs the server can say who manages it (SPEC-17 §3.2).
        "can_be_confirmed": (households.can_be_confirmed(session, me) if i_wait
                             else nobody and households.any_can_be_confirmed(session, me)),
        "logins_waiting": households.logins_waiting(session, user),
        "sharing": household_sharing.for_page(session, user, me),
        "to_answer_members": {m.user_id for m in households.members_to_answer(session, user)},
        "to_answer": {m.user_id for m in households.to_answer(session, user)},
        # Managers only: what they typed can be someone's email address.
        "waiting": households.waiting(session, me.household_id) if manager else [],
        "household_invites": households.incoming(session, user),
        # Their names are all a member sees of them (SPEC-16 §3).
        "people": [{"id": t.id, "name": t.display_name, "mine": t.owner_id == user.id}
                   for t in households.people(session, me.household_id)] if me else [],
        "can_bring": households.can_bring(session, user) if manager else [],
        "link_requests": households.link_requests(session, user) if manager else [],
        # Those a password brought in are closed to the others (SPEC-17 §3.2).
        "i_am_managed": me is not None and me.managed,
        "accounts": managed_accounts.listed(session, user),
        "cant_create": managed_accounts.cannot_create(session, user, request) if manager else "",
        "links_closed": managed_accounts.closed_here(request), "confirmed": confirm.is_fresh(request, user),
        "grace_days": deletion.GRACE_DAYS, "max_accounts": managed_accounts.MAX_ACCOUNTS,
        "open_people": {i for (i,) in session.query(TravelerIdentity.id).filter(
            scope.managed_people(session, user))} if manager else set(),
        "max_person": households.MAX_PERSON_NAME,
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


def _answer(session: Session, user: User, done: str, what, member_id: str) -> RedirectResponse:
    """About a manager only a password made (SPEC-17 §3.2): not for a session that
    shows no more than a password itself."""
    if not second_step.proven_session(session, user, user.passed_second_step):
        return RedirectResponse(f"{PAGE}?err={quote_plus('Sign in with your second step first.')}",
                                status_code=303)
    return _change(done, what, session, user, member_id)


def _confirm(session: Session, user: User, member_id: str) -> None:
    households.confirm_manager(session, user, member_id)
    session.commit()


@router.post(PAGE + "/members/{member_id}/confirm")
def household_confirm_manager(member_id: str, user: User = Depends(web_user),
                              session: Session = Depends(get_session)):
    return _answer(session, user, "They manage the household", _confirm, member_id)


def _confirm_member(session: Session, user: User, member_id: str) -> None:
    households.confirm_member(session, user, member_id)
    session.commit()


@router.post(PAGE + "/members/{member_id}/belongs")
def household_confirm_member(member_id: str, user: User = Depends(web_user),
                             session: Session = Depends(get_session)):
    return _answer(session, user, "They belong to the household", _confirm_member, member_id)


@router.post(PAGE + "/members/{member_id}/refuse")
def household_refuse_manager(member_id: str, user: User = Depends(web_user),
                             session: Session = Depends(get_session)):
    return _answer(session, user, "They are a member now", households.refuse_manager, member_id)


@router.post(PAGE + "/members/{member_id}/remove")
def household_remove(member_id: str, user: User = Depends(web_user),
                     session: Session = Depends(get_session)):
    return _change("Removed from the household", households.remove, session, user, member_id)


@router.post(PAGE + "/step-down")
def household_step_down(user: User = Depends(web_user), session: Session = Depends(get_session)):
    return _change("You are a member now", households.step_down, session, user)


@router.post(PAGE + "/sharing")
def household_share(on: str = Form(""), user: User = Depends(web_user),
                    session: Session = Depends(get_session)):
    """Their own choice to share the trips they make from now on (D-300)."""
    if on not in ("1", "0", "all-off"):
        raise HTTPException(status_code=400, detail="on: 1, 0 or all-off")
    done = {"1": "New trips you make are shared with your household",
            "0": "New trips you make aren't shared any more",
            "all-off": "Your household can't view those trips any more"}[on]
    return _change(done, lambda: household_sharing.turn(session, user, on == "1",
                                                        end_shared=on == "all-off"))


@router.post(PAGE + "/leave")
def household_leave(copies: CopyIds = [], user: User = Depends(web_user),   # noqa: B006
                    session: Session = Depends(get_session)):
    return _change("You left the household", households.leave, session, user, copies)


@router.post(PAGE + "/close")
def household_close(copies: CopyIds = [], user: User = Depends(web_user),   # noqa: B006
                    session: Session = Depends(get_session)):
    return _change("Household closed", households.close, session, user, copies)


# ------------------------------------------------------------------ people without a login
@router.post(PAGE + "/people")
def household_add_person(name: str = Form(""), user: User = Depends(web_user),
                         session: Session = Depends(get_session)):
    return _change("Added to the household", households.add_person, session, user, name)


@router.post(PAGE + "/people/bring")
def household_bring_in(traveler_id: Annotated[int, Form(ge=1, le=2**31 - 1)],
                       user: User = Depends(web_user),
                       session: Session = Depends(get_session)):
    return _change("Added to the household", households.bring_in, session, user, traveler_id)


@router.post(PAGE + "/people/{person_id}/rename")
def household_rename_person(person_id: PersonId, name: str = Form(""),
                            user: User = Depends(web_user),
                            session: Session = Depends(get_session)):
    return _change("Name saved", households.rename_person, session, user, person_id, name)


@router.post(PAGE + "/people/{person_id}/remove")
def household_remove_person(person_id: PersonId, user: User = Depends(web_user),
                            session: Session = Depends(get_session)):
    return _change("Deleted", households.remove_person, session, user, person_id)


@router.post(PAGE + "/people/{person_id}/hand-back")
def household_hand_back(person_id: PersonId, user: User = Depends(web_user),
                        session: Session = Depends(get_session)):
    return _change("Taken out of the household", households.hand_back, session, user, person_id)


@router.post(PAGE + "/people/{person_id}/login/{user_id}/approve")
def household_approve_link(person_id: PersonId, user_id: str, user: User = Depends(web_user),
                           session: Session = Depends(get_session)):
    done = _change("Linked. Their profiles are theirs now. To have their account in the "
                   "household, invite them.",
                   households.approve_link, session, user, person_id, user_id)
    them = session.get(User, user_id)
    if "?msg=" in done.headers["location"] and them is not None and them.email:
        send_email(them.email, "Run·dere: your account is linked",
                   f"{user.username} linked your Run·dere account ({them.username}) to you as a "
                   "traveller. Your profiles are yours now. Trips owned by other people "
                   "open when their owner agrees.")
    return done


@router.post(PAGE + "/people/{person_id}/login/{user_id}/decline")
def household_decline_link(person_id: PersonId, user_id: str, user: User = Depends(web_user),
                           session: Session = Depends(get_session)):
    return _change("Request dismissed", households.decline_link, session, user, person_id, user_id)


# ------------------------------------------------------------------ the other person
@router.post(PAGE + "/invitations/{invite_id}/accept")
def household_accept(invite_id: str, user: User = Depends(web_user),
                     session: Session = Depends(get_session)):
    joined: list[str | None] = []
    done = _change("You joined the household",
                   lambda: joined.append(households.accept(session, user, invite_id)))
    if any(joined):
        done.background = BackgroundTask(households.tell_joined, user.id, joined[0])
    return done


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
