"""The Sharing tab's links to people on other servers (SPEC-14 §5.3).

- **POST /trips/{id}/links**                    invite someone. The answer is a page
  that shows the link once.
- **POST /trips/{id}/links/{link_id}/details**  send notes and booking references, or stop.
- **POST /trips/{id}/links/{link_id}/remove**   cancel an invitation, or remove a link.

Only whoever decides who sees the trip (`scope.can_share_trip`), as for sharing.
What the other server calls is app/link_routes.py.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app import authn, scope, trip_links
from app.db import get_session
from app.trips.routes import _to_sharing, templates

router = APIRouter(prefix="/trips")


def _trip(session: Session, request: Request, trip_id: str):
    trip, me = scope.trip_or_none(session, request, trip_id), scope.user_of(request)
    if trip is None or me is None:
        raise HTTPException(404, "trip not found")
    if not trip_links.can_control(me, trip):
        raise HTTPException(403, "Only the trip's owner can change sharing.")
    return trip, me


def _page(request: Request, trip, status: int = 200, **ctx) -> HTMLResponse:
    return templates.TemplateResponse(
        request, "link_invited.html", {"request": request, "trip": trip, **ctx},
        status_code=status, headers={"Cache-Control": "no-store"})


@router.post("/{trip_id}/links", response_class=HTMLResponse,
             dependencies=[Depends(authn.refuse_connected_apps)])
def invite(trip_id: str, request: Request, role: str = Form(""), name: str = Form(""),
           traveler_id: str = Form(""), details: bool = Form(False), email: str = Form(""),
           same_person: bool = Form(False),
           session: Session = Depends(get_session)):
    """Not a redirect like the tab's other forms: the link is shown once, and must
    not travel in an address or a cookie to get there."""
    trip, me = _trip(session, request, trip_id)
    try:
        to = trip_links.check_email(me, email)
        link, code = trip_links.invite(
            session, me, trip, role=role, name=name, details=details, same=same_person,
            traveler_id=int(traveler_id) if traveler_id.isdecimal() else None)
    except trip_links.SamePerson as why:
        return _page(request, trip, 400, was_here=why.name, email=email)
    except trip_links.Refused as why:
        return _page(request, trip, 400, error=str(why))
    sent = trip_links.send(session, to, trip, link, code) if to else None
    return _page(request, trip, link=link, url=trip_links.url(code), days=trip_links.CODE_DAYS,
                 to=to, sent=sent)


@router.post("/{trip_id}/links/{link_id}/details",
             dependencies=[Depends(authn.refuse_connected_apps)])
def details(trip_id: str, link_id: str, request: Request, details: bool = Form(False),
            session: Session = Depends(get_session)) -> RedirectResponse:
    trip, _ = _trip(session, request, trip_id)
    trip_links.set_details(session, trip, link_id, details)
    return _to_sharing(trip.id)


@router.post("/{trip_id}/links/{link_id}/remove")
def remove(trip_id: str, link_id: str, request: Request,
           session: Session = Depends(get_session)) -> RedirectResponse:
    trip, me = _trip(session, request, trip_id)
    trip_links.remove(session, me, trip, link_id)
    return _to_sharing(trip.id)
