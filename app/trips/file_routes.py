"""The trip file's pages (SPEC-13 §7.6, D-276; the format is app/trip_file.py).

- **POST /trips/{id}/trip-file**          the owner downloads one trip as a zip.
- **/trips/import**                       choose a file (POST uploads it).
- **/trips/import/{token}**               what it holds; POST imports it.
- **POST /trips/import/{token}/cancel**   throw the upload away.

Web only, like the archive: `confirm.web_user` refuses bearer credentials, and
with sign-in off the pages don't exist. Importing also asks who you are again
(§7.7). Making a file doesn't: the trip's PDF gives the same reader as much, and
the owner can already make that. Closed on a demo server (D-198).
"""
from __future__ import annotations

import asyncio
import logging
import time
import traceback
from collections import Counter
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.requests import ClientDisconnect

from app import confirm, import_store, scope, trip_file
from app.archive_read import BadArchive
from app.db import SessionLocal, get_session
from app.models import AccountEvent, TravelerIdentity, User
from app.trips.routes import fmt_date, templates
from app.trips.types import get_type

log = logging.getLogger("rundere.trip_file")
router = APIRouter()
KIND = "trip"
IMPORT = import_store.UPLOAD_PATH
# An upload keeps its sender from starting another, so it has to end. The whole of
# one: 100 MB at half a megabit a second is 28 minutes. Between two pieces of it: a
# phone changing networks is back in less.
UPLOAD_SECONDS, SILENT_SECONDS = 30 * 60, 60


# --------------------------------------------------------------------------- making one
@router.post("/trips/{trip_id}/trip-file")
def download(trip_id: str, request: Request, notes: bool = Form(False),
             booking: bool = Form(False), user: User = Depends(confirm.web_user),
             session: Session = Depends(get_session)):
    trip = scope.trip_or_none(session, request, trip_id)
    if trip is None:
        raise HTTPException(404, "trip not found")
    # The owner, not an admin tidying an ownerless trip: it says who made it.
    if (scope.trip_role(session, user, trip) != "owner"
            or not scope.can_manage_trip(session, user, trip)):
        raise HTTPException(403, "only the trip's owner can make a trip file")
    try:
        data = trip_file.build(session, user, trip, notes=notes, booking=booking)
    except trip_file.NotPossible as why:
        raise HTTPException(409, str(why)) from None
    session.add(AccountEvent(user_id=user.id, actor_id=user.id, action="trip_file_made"))
    session.commit()
    real = quote(trip_file.file_name(trip, ascii_only=False), safe="")
    return Response(data, media_type="application/zip", headers={
        "Content-Disposition": f'attachment; filename="{trip_file.file_name(trip)}"; '
                               f"filename*=UTF-8''{real}",
        "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})


# --------------------------------------------------------------------------- importing one
def _page(request: Request, user: User, error: str = "", status: int = 200) -> HTMLResponse:
    resp = templates.TemplateResponse(request, "trip_import.html", {
        "request": request, "error": error, "max_mb": import_store.settings.import_max_mb,
        "waiting": import_store.waiting(user.id, KIND), "file": None}, status_code=status)
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _ask_who() -> RedirectResponse:
    return RedirectResponse(confirm.page_url(IMPORT), status_code=303)


@router.get(IMPORT, response_class=HTMLResponse)
def import_page(request: Request, user: User = Depends(confirm.web_user)):
    # Asked before the upload, so nobody sends a file only to be turned back.
    return _page(request, user) if confirm.is_fresh(request, user) else _ask_who()


@router.post(IMPORT)
async def upload(request: Request, user: User = Depends(confirm.web_user)):
    if not confirm.is_fresh(request, user):          # before a byte of it is read
        return _ask_who()
    try:
        with import_store.uploading(user.id):        # from the first byte to the last check
            return await take_upload(request, user, _page, kind=KIND, url=IMPORT,
                                     check=trip_file.read, choose="Choose a trip file first.")
    except import_store.Busy:
        return await run_in_threadpool(
            _page, request, user, "Another file of yours is still being sent. Wait for it "
            "to finish, then try again.", 409)


class _Stalled(Exception):
    """The upload stopped arriving, or took too long."""


def _in_time(request: Request) -> Request:
    """The request, whose body must keep coming. What was received of it is
    closed, and so deleted, when reading it fails (starlette's form parser)."""
    # Longer where the admin lets people send more.
    size = max(1.0, import_store.settings.import_max_mb / 100)
    deadline = time.monotonic() + UPLOAD_SECONDS * size

    async def receive():
        try:
            return await asyncio.wait_for(
                request.receive(), min(SILENT_SECONDS, deadline - time.monotonic()))
        except TimeoutError:
            raise _Stalled from None
    return Request(request.scope, receive)


async def take_upload(request: Request, user: User, page, *, kind: str, url: str, check,
                      choose: str) -> Response:
    """The upload both imports share (app/import_routes.py has the other). What
    passes `check` waits as `kind` under `url`; else `page(request, user, error,
    status)` says why not."""
    too_large = f"That file is larger than {import_store.settings.import_max_mb} MB."
    try:
        form = await _in_time(request).form(max_files=1, max_fields=1)
    except _Stalled:
        resp = await run_in_threadpool(
            page, request, user, "The file stopped arriving, or took too long. "
            "Check your connection, then send it again.", 408)
        resp.headers["Connection"] = "close"         # the rest of it isn't wanted
        return resp
    except ClientDisconnect:                         # the size cap cut it off (app/main.py)
        return await run_in_threadpool(page, request, user, too_large, 413)
    try:
        sent = form.get("file")
        if not isinstance(sent, UploadFile) or not sent.filename:
            return await run_in_threadpool(page, request, user, choose, 400)
        try:
            # Kept only if it is a file we could import.
            token = await run_in_threadpool(import_store.save, user.id, kind, sent.file, check)
        except import_store.TooLarge:
            return await run_in_threadpool(page, request, user, too_large, 413)
        except BadArchive as why:
            return await run_in_threadpool(page, request, user, str(why), 400)
    finally:
        await form.close()
    return RedirectResponse(f"{url}/{token}", status_code=303)


def _gone(request: Request, user: User) -> HTMLResponse:
    return _page(request, user, "That upload isn't here any more. Choose the file again.", 404)


@router.get(IMPORT + "/{token}", response_class=HTMLResponse)
def preview(token: str, request: Request, user: User = Depends(confirm.web_user),
            session: Session = Depends(get_session)):
    if not confirm.is_fresh(request, user):
        return _ask_who()
    path = import_store.find(user.id, KIND, token)
    if path is None:
        return _gone(request, user)
    try:
        tf = trip_file.read(path)
    except BadArchive as why:                        # it passed once; the disk changed it
        import_store.discard(path)
        return _page(request, user, str(why), 400)
    except FileNotFoundError:                        # replaced or cancelled in another tab
        return _gone(request, user)
    resp = templates.TemplateResponse(request, "trip_import.html", {
        "request": request, "error": "", "token": token, **_preview(session, user, tf)})
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _preview(session: Session, user: User, tf: trip_file.TripFile) -> dict:
    trip, gone = trip_file.earlier(session, user, tf)
    mine = trip_file.own_people(session, user)
    me = session.get(TravelerIdentity, user.traveler_id) if user.traveler_id else None
    my_name = me.display_name.casefold() if me is not None else None
    counts = Counter(i["type"] for i in tf.trip["timeline"])
    people = [{"ref": p["ref"], "name": p["name"], "made_it": p["is_me"],
               "known": p["name"].casefold() in mine} for p in tf.trip["travellers"]]
    return {
        "file": tf,
        "start": fmt_date(tf.trip["start_date"]), "end": fmt_date(tf.trip["end_date"]),
        "made_on": fmt_date(tf.made_on),
        "counts": [{"label": get_type(t).label, "count": n} for t, n in counts.most_common()],
        "cancelled_items": sum(1 for i in tf.trip["timeline"] if i["cancelled_at"]),
        "people": people, "can_be_me": me is not None,
        # A first guess the person can change: the name that is their own.
        "me_ref": next((p["ref"] for p in people if p["name"].casefold() == my_name), ""),
        "already": trip, "gone": gone,
    }


@router.post(IMPORT + "/{token}")
async def confirm_import(token: str, request: Request, user: User = Depends(confirm.web_user)):
    if not confirm.is_fresh(request, user):
        return _ask_who()                            # the file waits; the page offers it
    form = await request.form(max_files=0, max_fields=trip_file.MAX_PEOPLE + 10)
    reuse = {k[5:] for k, v in form.items() if k.startswith("with-") and v == "mine"}
    try:
        trip_id = await run_in_threadpool(_import, user.id, token, me=str(form.get("me") or ""),
                                          reuse=reuse, again=form.get("again") == "1")
    except ImportFailed:
        return await run_in_threadpool(
            _page, request, user, "Something went wrong here and nothing was imported. Your "
            "file is still waiting, so you can try again.", 500)
    if trip_id is None:
        return await run_in_threadpool(_gone, request, user)
    if trip_id:
        return RedirectResponse(f"/trips/{trip_id}", status_code=303)
    # Already here, or deleted since and not asked for: the preview says which. It
    # is found by the store's own token, so nothing from the request is in the URL.
    waiting = await run_in_threadpool(import_store.waiting, user.id, KIND)
    if waiting is None:
        return await run_in_threadpool(_gone, request, user)
    return RedirectResponse(f"{IMPORT}/{waiting}", status_code=303)


class ImportFailed(RuntimeError):
    """Our fault; nothing was written."""


def _import(user_id: str, token: str, *, me: str, reuse: set[str], again: bool) -> str | None:
    """The new trip's id; "" when nothing was written and the preview has the
    reason; None when the upload is gone."""
    taken = import_store.take(user_id, KIND, token)
    if taken is None:
        return None
    try:
        tf = trip_file.read(taken)
        with SessionLocal() as session:
            person = session.get(User, user_id)
            trip = trip_file.import_trip(session, person, tf, me=me, reuse=reuse, again=again)
            trip_id = trip.id
    except (trip_file.Already, trip_file.NeedsAsking):
        import_store.put_back(taken)
        return ""
    except Exception as ex:
        import_store.put_back(taken)                 # nothing was written: they can retry
        # Where, never what: a database error's text holds the values it was given,
        # which here are someone's trip. So the error itself goes no further.
        log.error("trip file: an import failed (%s)\n%s", type(ex).__name__,
                  "".join(traceback.format_tb(ex.__traceback__)))
        raise ImportFailed from None
    import_store.discard(taken)
    return trip_id


@router.post(IMPORT + "/{token}/cancel")
def cancel(token: str, user: User = Depends(confirm.web_user)):
    path = import_store.find(user.id, KIND, token)
    if path is not None:
        import_store.discard(path)
    return RedirectResponse("/trips", status_code=303)
