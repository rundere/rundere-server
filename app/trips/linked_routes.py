"""Trips on other servers: joining, refreshing, leaving (SPEC-14 §3, §6; the rules are in
app/linked_trips.py).

- **GET /trips/join**              paste an invitation. One that comes after the `#` is
  read by the page's script (static/join_trip.js) and waits for a click.
- **POST /trips/join/preview**     ask the host what it is for. Changes nothing.
- **POST /trips/join**             join.
- **POST /trips/linked/{id}/dismiss**  close the notice that a trip ended.
- **POST /trips/{id}/linked/refresh**  what the trip page asks when its copy is old, and
  "Try again".
- **POST /trips/{id}/linked/confirm**  yes, that is still the right server.
- **POST /trips/{id}/leave**

An invitation is a secret until it is used: it travels in form bodies, never in an
address, a redirect or a log. The routes that wait for the host take no session, so no
database connection waits with them, and run in a worker thread.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from app import authn, db, linked_trips, scope
from app.db import get_session
from app.trips.routes import _refresh, fmt_date, templates

# Which server a person trusts, and what goes to it, is theirs to say (D-292): no address
# here is for a connected assistant. One that opens a trip by the API or MCP gets the copy.
router = APIRouter(prefix="/trips", dependencies=[Depends(authn.refuse_connected_apps)])

# Not `Referrer-Policy: no-referrer`: browsers then send `Origin: null` with the form, which
# the cross-site check refuses (app/main.py). An address after the "#" is in no referrer.
_PRIVATE = {"Cache-Control": "no-store"}


def _joining(request: Request):
    """The person, where joining is on. A 404 like any address that isn't there."""
    me = scope.user_of(request)
    if me is None or not linked_trips.joining():
        raise HTTPException(404)
    return me


def _page(request: Request, status: int = 200, **ctx) -> HTMLResponse:
    return templates.TemplateResponse(request, "join_trip.html", {"request": request, **ctx},
                                      status_code=status, headers=_PRIVATE)


@router.get("/join", response_class=HTMLResponse)
def join_page(request: Request, me=Depends(_joining)):
    return _page(request)


@router.post("/join/preview", response_class=HTMLResponse)
def preview(request: Request, invitation: str = Form(""), me=Depends(_joining)):
    """Not a redirect: the invitation must not travel in an address to get there."""
    try:
        host_url, found = linked_trips.preview(db.SessionLocal, me.id, invitation)
    except linked_trips.Refused as why:
        return _page(request, 400, error=str(why))
    with db.SessionLocal() as session:
        name, server = linked_trips.introduces(session, me)
    return _page(request, found=found, host=linked_trips.link_client.host_name(host_url),
                 invitation=invitation.strip(), name=name, server=server,
                 dates=" – ".join(fmt_date(d) for d in (found.start_date, found.end_date) if d))


@router.post("/join", response_class=HTMLResponse)
def join(request: Request, invitation: str = Form(""), me=Depends(_joining)):
    try:
        joined = linked_trips.join(db.SessionLocal, me.id, invitation)
    except linked_trips.Refused as why:
        return _page(request, 400, error=str(why))
    return RedirectResponse(f"/trips/{joined.trip_id}" + ("?joined=already" if joined.already
                                                          else ""), status_code=303)


@router.post("/linked/{link_id}/dismiss")
def dismiss(link_id: str, request: Request,
            session: Session = Depends(get_session)) -> RedirectResponse:
    me = scope.user_of(request)
    if me is None or not linked_trips.dismiss(session, me, link_id):
        raise HTTPException(404)
    return RedirectResponse("/trips", status_code=303)


def _copy(session: Session, request: Request, trip_id: str):
    trip = scope.linked_trip_or_none(session, scope.user_of(request), trip_id)
    if trip is None:
        raise HTTPException(404, "trip not found")
    return trip


@router.post("/{trip_id}/linked/refresh")
def refresh(trip_id: str, request: Request, again: bool = Form(False)) -> Response:
    """204 when the page is right as it is, else a reload (htmx) or a redirect (a form)."""
    with db.SessionLocal() as session:
        trip = _copy(session, request, trip_id)
        page, link = f"/trips/{trip.id}", linked_trips.of(session, trip)
        ask = link is not None and (again or linked_trips.stale(link))
        link_id = link.id if link is not None else None
    form = request.headers.get("hx-request") is None
    try:
        came = (linked_trips.refresh_for(db.SessionLocal, scope.user_of(request).id, link_id,
                                         again=again) if ask else "same")
    except linked_trips.Refused as why:
        return _page(request, 429, error=str(why)) if form else Response(status_code=204)
    if form:
        return RedirectResponse("/trips" if came == "ended" else page,
                                status_code=303)
    if came == "ended":
        return Response(headers={"HX-Redirect": "/trips"})
    return Response(status_code=204) if came in ("same", "skipped") else _refresh()


@router.post("/{trip_id}/linked/confirm")
def confirm(trip_id: str, request: Request, server_id: str = Form(""),
            session: Session = Depends(get_session)) -> Response:
    trip = _copy(session, request, trip_id)
    page = f"/trips/{trip.id}"
    try:
        linked_trips.confirm(session, trip, server_id)
    except linked_trips.Refused as why:
        return _page(request, 400, error=str(why))
    return RedirectResponse(page, status_code=303)


@router.post("/{trip_id}/leave")
def leave(trip_id: str, request: Request,
          session: Session = Depends(get_session)) -> RedirectResponse:
    """Works with joining turned off too: leaving takes nobody's agreement."""
    linked_trips.leave(session, _copy(session, request, trip_id))
    return RedirectResponse("/trips", status_code=303)
