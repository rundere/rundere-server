"""Run·dere — what a trip's host answers to other servers (SPEC-14 §5.2).

- **GET /join**               the page behind an invitation. The code is after the
  `#`, so the browser keeps it; static/join.js reads it there.
- **POST /link/v1/preview**   a code in, what the invitation is for out.
- **POST /link/v1/join**      a code traded for a credential.
- **GET /link/v1/trip**       the trip (app/link_payload.py), with an ETag.
- **POST /link/v1/trip/edits**  a traveller changes one item (app/link_edits.py).
- **DELETE /link/v1/trip**    the guest leaves.

Nothing here looks at who is signed in: these routes take a code or a link's own
credential, never a session, an app's token or a personal token, and a credential
is looked up only here. Bodies are read by hand, because a validation error from
FastAPI repeats what was sent, and what is sent is secret.

**Limits.** A code or credential is looked up before anything is refused, so a
stranger who shares a guest's address (a home, a phone network, a proxy that
doesn't pass addresses on) can't lock the guest out. Only failures are counted by
address, and only they are refused by it: never add a limit by address in front of
the lookup. A junk request costs one indexed read at most, and how many of them
arrive is for the proxy to limit (SPEC-14 §5.2).

`guard` stands in front of all of it (app/main.py): nothing is stored on the way,
and with hosting off every method gets the 404 of an address that isn't there.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
from collections import Counter
from contextlib import contextmanager

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

from app import link_edits, link_payload, server_identity, trip_links
from app.auth import RateLimiter, client_ip
from app.db import get_session
from app.models import Trip

log = logging.getLogger("rundere.links")

MAX_BODY = 8192
BODY_SECONDS = 5                         # for all of it: a trickle holds a request slot
_SERVER_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
# A host name (or address) and a port: nothing a sentence could hide in.
_SERVER = re.compile(r"(?=.{1,255}\Z)([A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?|\[[0-9A-Fa-f:.]+\])"
                     r"(:[0-9]{1,5})?")

# Codes that can't be used and credentials nobody has, by address.
bad_code_limiter = RateLimiter(30, 10 * 60)
bad_credential_limiter = RateLimiter(30, 10 * 60)
# Everything a known link asks, by link. A refresh is due every 5 minutes at most.
link_limiter = RateLimiter(120, 60 * 60)
# Changes have their own, so that a busy evening of planning doesn't stop the refreshes.
edit_limiter = RateLimiter(240, 60 * 60)
AT_ONCE = 2                              # changes of one link in hand, in this process
_editing: Counter[str] = Counter()
_editing_lock = threading.Lock()


async def guard(request: Request, call_next):
    """Middleware, so that it covers what never reaches a route here: a method a
    path doesn't have, an unknown path, a body refused for its size, a demo server's
    own 404. With hosting off the request goes on to an address nothing answers, so
    its 404 is the usual one, headers and all."""
    path = request.url.path
    if path != "/join" and not path.startswith("/link/"):
        return await call_next(request)
    if not trip_links.hosting():
        request.scope["path"] = "/link/-"
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    return response


router = APIRouter(include_in_schema=False)


def _fail(status: int, detail: str, **headers) -> HTTPException:
    return HTTPException(status, detail, headers=headers)


def _slow_down(seconds: int = 600) -> HTTPException:
    return _fail(429, "too many requests, try again later", **{"Retry-After": str(seconds)})


def _gone() -> HTTPException:
    return _fail(410, "this trip is no longer shared")


# --------------------------------------------------------------------------- the page
@router.get("/join", response_class=HTMLResponse)
def join_page(request: Request):
    from app.accounts_routes import templates
    return templates.TemplateResponse(request, "join.html", {}, headers={
        "Referrer-Policy": "no-referrer"})


# --------------------------------------------------------------------------- codes
def _no_invitation(request: Request) -> HTTPException:
    """The one answer for every code that can't be used, until there were too many."""
    address = client_ip(request)
    if bad_code_limiter.blocked(address):
        return _slow_down()
    bad_code_limiter.record(address)
    return _fail(404, "this invitation can't be used")


async def _raw(request: Request, limit: int) -> bytes:
    raw = b""
    try:
        async with asyncio.timeout(BODY_SECONDS):
            async for chunk in request.stream():
                raw += chunk
                if len(raw) > limit:
                    raise _fail(413, "request too large")
    except TimeoutError:
        raise _fail(408, "the request took too long to arrive") from None
    return raw


async def _body(request: Request) -> dict:
    """The JSON object sent, or a 400 that repeats none of it."""
    raw = await _raw(request, MAX_BODY)
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        body = None
    if not isinstance(body, dict):
        raise _fail(400, "expected a JSON object")
    return body


def _secret(body: dict, key: str) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not trip_links.SECRET.fullmatch(value):
        raise _fail(400, f"{key}: expected 43 characters of base64url")
    return value


def _code(request: Request, body: dict) -> str:
    """A code of the wrong shape is one more wrong code."""
    value = body.get("code")
    if not isinstance(value, str) or not trip_links.SECRET.fullmatch(value):
        raise _no_invitation(request)
    return value


def _plain(value) -> str | None:
    """A name from another server: one line of printable text, or nothing."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise _fail(400, "name: expected text")
    text = " ".join("".join(c if c.isprintable() else " " for c in value).split())
    return text[:trip_links.NAME_MAX].strip() or None


def _invitation(session: Session, link, trip) -> dict:
    return {"version": link_payload.VERSION, "server_id": server_identity.server_id(session),
            "role": link.role, "details": bool(link.details), "trip": link_payload.header(trip)}


@router.post("/link/v1/preview")
def preview(request: Request, body: dict = Depends(_body), session: Session = Depends(get_session)):
    found = trip_links.preview(session, _code(request, body))
    if found is None:
        raise _no_invitation(request)
    link, trip = found
    return JSONResponse({**_invitation(session, link, trip),
                         "invited_by": trip_links.inviter(session, trip, link)})


@router.post("/link/v1/join")
def join(request: Request, body: dict = Depends(_body), session: Session = Depends(get_session)):
    credential, name = _secret(body, "credential"), _plain(body.get("name"))
    server_id, server = body.get("server_id"), body.get("server")
    if not isinstance(server_id, str) or not _SERVER_ID.fullmatch(server_id):
        raise _fail(400, "server_id: expected the id at /.well-known/rundere")
    if server is not None and not (isinstance(server, str) and _SERVER.fullmatch(server)):
        raise _fail(400, "server: expected a host name")
    code = _code(request, body)
    if code == credential:
        # The owner, and whoever they sent the link through, know the code.
        raise _fail(400, "credential: make one, don't send the code")
    try:
        found = trip_links.join(session, code, credential, name=name,
                                server_id=server_id, server=server)
    except SQLAlchemyError as ex:
        # Not the error itself: a database's message holds the values it was given.
        session.rollback()
        log.error("a link could not be joined (%s)", type(ex).__name__)
        raise _fail(503, "try again shortly", **{"Retry-After": "5"}) from None
    if found is None:
        raise _no_invitation(request)
    link, trip, first = found
    mail = trip_links.owner_mail(session, link, trip, joined=True) if first else None
    # After the answer: a slow mail server mustn't cost the other side its reply.
    return JSONResponse(_invitation(session, link, trip),
                        background=BackgroundTask(trip_links.tell, mail) if mail else None)


# --------------------------------------------------------------------------- credentials
def _known(request: Request, session: Session, limiter: RateLimiter):
    """The link whose credential this is. 401 for one never seen, 410 for one that
    ended, which is said to nobody else."""
    scheme, _, credential = request.headers.get("authorization", "").partition(" ")
    link = (trip_links.find(session, credential)
            if scheme.lower() == "bearer" and trip_links.SECRET.fullmatch(credential) else None)
    if link is None:
        address = client_ip(request)
        if bad_credential_limiter.blocked(address):
            raise _slow_down()
        bad_credential_limiter.record(address)
        raise _fail(401, "unknown link", **{"WWW-Authenticate": "Bearer"})
    if not limiter.allow(link.id):
        raise _slow_down()
    if link.ended_at is not None:
        raise _gone()
    return link


def _link(request: Request, session: Session = Depends(get_session)):
    return _known(request, session, link_limiter)


def _editor(request: Request, session: Session = Depends(get_session)) -> str:
    """The link's id, with the database let go again: the body is still to come, as
    slowly as its sender likes."""
    link_id = _known(request, session, edit_limiter).id
    session.rollback()
    return link_id


async def _change(request: Request) -> bytes:
    return await _raw(request, link_edits.MAX_BODY)


@contextmanager
def _in_hand(link_id: str):
    """One of a link's two places. A change waits for the trip with a database connection
    in its hand, so a link that sends fifty at once would keep everyone else from theirs.
    A guest's server sends one at a time (§9); the second place is for the same one sent
    again after its answer was lost."""
    with _editing_lock:
        if _editing[link_id] >= AT_ONCE:
            raise _slow_down(5)
        _editing[link_id] += 1
    try:
        yield
    finally:
        with _editing_lock:
            _editing[link_id] -= 1
            if not _editing[link_id]:
                del _editing[link_id]


def _asked(request: Request) -> set[str]:
    return link_payload.accepts(request.headers.get(link_payload.ACCEPTS))


def _same(header: str, etag: str) -> bool:
    """If-None-Match. A proxy that compresses marks the tag as weak."""
    return any(t.strip().removeprefix("W/") == etag for t in header.split(","))


@router.get("/link/v1/trip")
def trip(request: Request, link=Depends(_link), session: Session = Depends(get_session)):
    found = trip_links.open_trip(session, link)
    if found is None and session.get(Trip, link.trip_id) is None:
        trip_links.leave(session, link)      # invited while the trip was being deleted
        raise _gone()
    if found is None:
        # Paused: the owner is away (deactivated, or waiting to be deleted), or hasn't
        # said yet that a link made with only their password was theirs. It may go
        # on, so not a 410, which would delete the copy (§5.4).
        raise HTTPException(404)
    # Said by a guest's server that can edit (§9), and one that reads costs (D-298). One
    # that can't gets what it always got.
    asked = _asked(request)
    try:
        doc = link_payload.document(session, link, found,
                                    server_id=server_identity.server_id(session),
                                    editing=link_payload.EDITING in asked
                                    and link_edits.may_edit(session, link, found),
                                    costs=link_payload.COSTS in asked)
        data, etag = link_payload.encode(doc)
        fresh = _same(request.headers.get("if-none-match", ""), etag)
        if not fresh:
            link_payload.check(doc)
    except link_payload.TooLarge:
        raise _fail(413, "this trip is too large to share with another server") from None
    except link_payload.Refused:
        log.error("trip %s could not be written for another server", found.id)
        raise _fail(500, "this trip can't be read right now") from None
    trip_links.seen(session, link)
    headers = {"ETag": etag}
    if fresh:
        return Response(status_code=304, headers=headers)
    return Response(data, media_type="application/json", headers=headers)


def _answer(status: int, data: bytes | None = None, etag: str | None = None,
            **said) -> Response:
    """`said`, with the trip as it is now beside it when there is one."""
    start = json.dumps({"version": link_payload.VERSION, **said}).encode()
    if data is None:
        return Response(start, status, media_type="application/json")
    return Response(start[:-1] + b',"trip":' + data + b"}", status, {"ETag": etag},
                    media_type="application/json")


# The credential is looked up before the body is read: `link_id` stays in front.
@router.post("/link/v1/trip/edits")
def edit(request: Request, link_id: str = Depends(_editor), raw: bytes = Depends(_change),
         session: Session = Depends(get_session)):
    try:
        change = link_edits.read(raw)
        with _in_hand(link_id):
            ref, data, etag = link_edits.apply(session, link_id, change,
                                               costs=link_payload.COSTS in _asked(request))
    except link_edits.Refused as why:
        session.rollback()
        return _answer(link_edits.STATUS[why.code], why.current, why.etag, code=why.code,
                       **({"ref": why.ref} if why.ref else {}))
    except link_edits.Ended:
        raise _gone() from None
    except link_edits.Paused:
        raise HTTPException(404) from None
    except link_edits.TooMany:
        raise _slow_down() from None
    except link_payload.TooLarge:
        raise _fail(413, "this trip is too large to share with another server") from None
    except link_payload.Refused:
        session.rollback()
        log.error("a trip could not be written for another server after a change")
        raise _fail(500, "this trip can't be read right now") from None
    except SQLAlchemyError as ex:
        # Not the error itself: a database's message holds the values it was given.
        session.rollback()
        log.error("a change from another server could not be saved (%s)", type(ex).__name__)
        raise _fail(503, "try again shortly", **{"Retry-After": "5"}) from None
    return _answer(200, data, etag, ref=ref)


@router.delete("/link/v1/trip")
def leave(link=Depends(_link), session: Session = Depends(get_session)):
    """Works while the owner is away too: leaving takes nobody's agreement."""
    trip_links.leave(session, link)
    return Response(status_code=204)
