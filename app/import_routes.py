"""Account › Import my data (SPEC-13 §7, D-275).

- **/account/import**                    choose an archive (POST uploads it), or how the
                                         last import went, with what to do next (§7.5).
- **/account/import/status**             the progress panel alone, polled while one runs.
- **/account/import/carry-on**           go on with one that stopped (POST).
- **/account/import/done**               put the summary away (POST).
- **/account/import/{token}**            what it holds and what is asked; POST imports it.
- **/account/import/{token}/cancel**     throw the upload away (POST).

Web only, like the export: `confirm.web_user` refuses bearer credentials, so there is
no way here through /api/v1, MCP or a token, and no route to anyone else's account.
Everything that reads or starts something also asks who the person is again (§7.7).
With sign-in off the pages don't exist, and they are closed on a demo server (D-198).
"""
from __future__ import annotations

from functools import partial

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app import archive_import, confirm, import_jobs, import_store, scope, second_step
from app import documents as documents_svc
from app.archive_routes import _size, templates
from app.archive_rows import MAX_PERSONS, MAX_TRIPS
from app.db import SessionLocal, get_session
from app.models import TravelerIdentity, User
from app.trips.file_routes import take_upload
from app.trips.routes import fmt_date

router = APIRouter()
KIND, IMPORT = import_jobs.KIND, import_store.ACCOUNT_PATH
LOOK_WAIT = 2                            # seconds a second look waits for the first
RUNNING = "An import is running. Wait for it to finish, then try again."


def _show(request: Request, name: str, status: int = 200, **ctx) -> HTMLResponse:
    resp = templates.TemplateResponse(request, name, ctx, status_code=status)
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _page(request: Request, user: User, error: str = "", status: int = 200) -> HTMLResponse:
    with SessionLocal() as session:
        me = session.get(TravelerIdentity, user.traveler_id) if user.traveler_id else None
        has_me = me is not None
    return _show(request, "account_import.html", status, u=user, error=error, has_me=has_me,
                 confirmed=confirm.is_fresh(request, user), run=_run(user.id),
                 max_mb=import_store.settings.import_max_mb, fmt_date=fmt_date,
                 waiting=import_store.waiting(user.id, KIND), plan=None)


def _run(user_id: str) -> dict | None:
    """The last import, as the panel shows it."""
    doc = import_jobs.state(user_id)
    if doc is None:
        return None
    did = doc["did"]
    return {**doc, "made": len(doc["trips"]), "remarks": _remarks(did),
            "values_text": ", ".join(v.lower() for v in doc["values"])}


def _n(count: int, one: str, many: str) -> str:
    return f"{count} {one if count == 1 else many}"


# What didn't come over, or came over differently: (kind, what happened) -> (one, many).
_REMARKS = {
    ("trip", "left"): ("trip you didn't choose", "trips you didn't choose"),
    ("trip", "unfit"): ("trip that can't be brought over, as the preview said",
                        "trips that can't be brought over, as the preview said"),
    ("trip", "gone"): ("trip that was here before wasn't brought back",
                       "trips that were here before weren't brought back"),
    ("person", "unfit"): ("person whose details weren't in the form Run·dere uses: only the name came",
                          "people whose details weren't in the form Run·dere uses: only the names came"),
    ("journal", "loose"): ("journal entry came without its trip, which isn't here",
                           "journal entries came without their trips, which aren't here"),
    ("document", "skipped"): ("file skipped: this server can't scan files right now",
                              "files skipped: this server can't scan files right now"),
    ("document", "refused"): (
        "file refused: too big, no room left, or not a file Run·dere takes",
        "files refused: too big, no room left, or not files Run·dere takes"),
    ("document", "removed"): ("file you had already deleted before the export: only its name is in the archive",
                              "files you had already deleted before the export: only their names are in the archive"),
}
_THINGS = {"journal": ("journal entry", "journal entries"), "place": ("place", "places"),
           "list": ("place list", "place lists"), "document": ("file", "files"),
           "capture": ("capture", "captures"), "inventory": ("packing item", "packing items"),
           "template": ("packing template", "packing templates"), "bag": ("bag", "bags")}


def _remarks(did: dict) -> list[str]:
    out = []
    for kind, row in did.items():
        for what, count in row.items():
            if not count:
                continue
            if (kind, what) in _REMARKS:
                out.append(_n(count, *_REMARKS[kind, what]))
            elif what == "gone" and kind in _THINGS:
                out.append(_n(count, *_THINGS[kind]) + " from before, not here any more and not brought back")
            elif what == "unfit" and kind in _THINGS:
                out.append(_n(count, *_THINGS[kind]) + " left out: not in the form Run·dere uses")
    return out


def _ask_who() -> RedirectResponse:
    return RedirectResponse(confirm.page_url(IMPORT), status_code=303)


def _gone(request: Request, user: User) -> HTMLResponse:
    return _page(request, user, "That upload isn't here any more. Choose the file again.", 404)


# --------------------------------------------------------------------------- the page and the upload
@router.get(IMPORT, response_class=HTMLResponse)
def import_page(request: Request, user: User = Depends(confirm.web_user)):
    return _page(request, user)


@router.post(IMPORT)
async def upload(request: Request, user: User = Depends(confirm.web_user)):
    if not confirm.is_fresh(request, user):          # before a byte of it is read
        return _ask_who()
    if user.traveler_id is None:
        return await run_in_threadpool(_page, request, user, "Set up your traveller first.", 409)
    if await run_in_threadpool(import_jobs.no_room, request.headers.get("content-length")):
        return await run_in_threadpool(
            _page, request, user, "This server doesn't have enough free space for that file "
            "right now.", 507)
    try:
        with import_store.uploading(user.id):
            return await take_upload(request, user, _page, kind=KIND, url=IMPORT,
                                     check=partial(import_jobs.check, user.id), choose="Choose your archive first.")
    except import_store.Busy:
        return await run_in_threadpool(
            _page, request, user, "Another file of yours is still being sent. Wait for it "
            "to finish, then try again.", 409)
    except import_jobs.ServerBusy:
        return await run_in_threadpool(
            _page, request, user, "This server is checking someone else's archive. Try again "
            "in a minute.", 503)


@router.get(IMPORT + "/status", response_class=HTMLResponse)
def status(request: Request, user: User = Depends(confirm.web_user)):
    return _show(request, "_import_status.html", u=user, run=_run(user.id),
                 fmt_date=fmt_date, confirmed=confirm.is_fresh(request, user))


@router.post(IMPORT + "/carry-on")
def carry_on(request: Request, user: User = Depends(confirm.web_user)):
    if not confirm.is_fresh(request, user):
        return _ask_who()
    try:
        if not import_jobs.carry_on(user.id):
            return _page(request, user, "The archive isn't here any more. Choose it again: what "
                                        "is already imported is skipped.", 404)
    except import_jobs.Busy:
        pass                                         # it is going on already
    return RedirectResponse(IMPORT, status_code=303)


@router.post(IMPORT + "/done")
def done(user: User = Depends(confirm.web_user)):
    import_jobs.forget(user.id)
    return RedirectResponse("/account", status_code=303)


# --------------------------------------------------------------------------- the preview
def _read(user: User, token: str) -> dict | None:
    path = import_store.find(user.id, KIND, token)
    return import_store.notes(path) if path is not None else None


@router.get(IMPORT + "/{token}", response_class=HTMLResponse)
def preview(token: str, request: Request, user: User = Depends(confirm.web_user),
            session: Session = Depends(get_session)):
    if not confirm.is_fresh(request, user):
        return _ask_who()
    try:
        with import_store.looking(user.id, LOOK_WAIT):
            return _preview(request, session, user, token)
    except import_store.Busy:
        return _page(request, user, "This archive is open in another tab. Try again in a "
                                    "moment.", 503)


def _preview(request: Request, session: Session, user: User, token: str) -> HTMLResponse:
    offer = _read(user, token)
    if offer is None:
        return _gone(request, user)
    person = session.get(User, user.id)
    me = session.get(TravelerIdentity, person.traveler_id) if person.traveler_id else None
    theirs = offer["me"]
    # As it is now, and not as it was when they sent the file.
    offer["values"] = archive_import.beside(session, person, offer, token)
    return _show(
        request, "account_import.html", u=user, error="", token=token, offer=offer,
        made_on=fmt_date(offer["exported_at"][:10]), fmt_date=fmt_date,
        has_me=me is not None, run=None, confirmed=True,
        other_name=theirs if me is None or theirs.casefold() != me.display_name.casefold() else "",
        gone=sum(k["gone"] for kind, k in offer["kinds"].items() if kind != "trip"),
        manager=scope.is_household_manager(session, person),
        no_files=documents_svc.status(session)[1],
        stored_size=_size(offer["count"]["stored_bytes"]),
        no_room=offer["count"]["stored_bytes"]
        > documents_svc.quota_bytes(person) - documents_svc.used_bytes(session, person))


@router.post(IMPORT + "/{token}")
async def start(token: str, request: Request, user: User = Depends(confirm.web_user)):
    if not confirm.is_fresh(request, user):
        return _ask_who()                            # the file waits; the page offers it
    form = await request.form(max_files=0, max_fields=MAX_TRIPS + 2 * MAX_PERSONS + 100)
    return await run_in_threadpool(_start, request, user, token,
                                   {k: str(v) for k, v in form.items()})


def _start(request: Request, user: User, token: str, form: dict[str, str]):
    offer = _read(user, token)
    if offer is None:
        return _gone(request, user)
    if user.traveler_id is None:                     # "me" in the archive has to be someone
        return _page(request, user, "Set up your traveller first.", 409)

    def persons(prefix: str) -> set[str]:
        return {p["person"] for n, p in enumerate(offer["people"]) if f"{prefix}-{n}" in form}
    choices = archive_import.Choices(
        trips={n for n in range(len(offer["trips"])) if f"trip-{n}" in form},
        same=persons("same"), household=persons("household"),
        values={k for k in archive_import.VALUES if form.get(f"value-{k}") == "archive"},
        seen={k: form[f"seen-{k}"] for k in archive_import.VALUES if f"seen-{k}" in form},
        again=form.get("again") == "1",
        copies={n for n in range(len(offer["trips"])) if f"copy-{n}" in form},
        journal=form.get("journal-copies") == "1")
    with SessionLocal() as session:
        proven = second_step.proven_session(session, user, user.passed_second_step)
    try:
        if not import_jobs.launch(user.id, token, choices, proven=proven):
            return _gone(request, user)
    except import_jobs.Busy:
        return _page(request, user, RUNNING, 409)
    return RedirectResponse(IMPORT, status_code=303)


@router.post(IMPORT + "/{token}/cancel")
def cancel(token: str, user: User = Depends(confirm.web_user)):
    path = import_store.find(user.id, KIND, token)
    if path is not None:
        import_store.discard(path)
    return RedirectResponse("/account", status_code=303)
