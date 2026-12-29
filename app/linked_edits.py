"""Run·dere — changing a trip on another server through its host: the guest's side
(SPEC-14 §9). The other end is app/link_edits.py.

`send` is the one way. The web, /api/v1 and MCP keep their own addresses, forms and
answers; for a linked trip each of the timeline's routes calls this before it does
anything else (`scope.edits_through_host`). A route that doesn't call it refuses, as every
write to a linked trip does.

**The host first.** Nothing is written here until the host has answered, and then what is
written is what it sent: the whole trip as it is now, by app/linked_trips.py's own code.
When it doesn't answer, or says no, the copy stays as it was and `NotSaved` says why.
Nothing is kept to be sent later.

**A change says only what changed**, compared with the copy, and which version of the item
it was made to. What the host cut short or kept back is therefore never sent back to it.

**Sent twice, made once.** Each change has an id. A form keeps its own while it is open, so
pressing Save again after a lost answer is the same change.

**Whose text is looked up.** Only what the person typed: a map link they pasted, a place
they wrote. The host's words and links go to no service from here (D-293), which is why
only the fields that changed are located.

The network is never waited for with the database open.
"""
from __future__ import annotations

import logging
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace

from sqlalchemy.orm import Session

from app import db, link_client, linked_trips, scope
from app.link_client import HostError
from app.models import LinkedTrip, Origin, TripActivity, TripActivityTraveler
from app.trip_outgoing import FIELDS, OTHER_LINK, TEXT_MAX, TIMES, _HTTP, moment, year_ok
from app.trips import geo as geo_svc
from app.trips import proposals, who
from app.trips.types import _maps_link

log = logging.getLogger("rundere.links")

LINE_MAX = 4000                          # as schemas/link/v1/edit.schema.json has them
CLAIM_WAIT = 5                           # seconds, for a refresh that is under way
SOON = 5                                 # a connection that broke within this is tried again

# Why a change wasn't made. The host's refusals keep the names it gives them.
STALE, MISSING, REUSED = "stale", "missing", "reused"
INVALID, NOT_NOW, FULL, NOT_ALLOWED = "invalid", "not_now", "full", "not_allowed"
UNSURE, PAUSED, BUSY, GONE, OFF = "unsure", "paused", "busy", "gone", "off"
STATUS = {STALE: 409, MISSING: 404, REUSED: 409, INVALID: 400, NOT_NOW: 409, FULL: 409,
          NOT_ALLOWED: 403, UNSURE: 503, PAUSED: 503, BUSY: 429, GONE: 404, OFF: 409}
_SAYS = {
    STALE: "This item changed on {host} in the meantime, so your change wasn't saved.",
    MISSING: "This item isn't on the trip any more, so nothing was changed.",
    REUSED: "An earlier try did reach {host}. This is how the trip is now.",
    INVALID: "{host} didn't accept that. Check the dates, times and links.",
    NOT_NOW: "That can't be done with this item as it is now. Nothing was changed.",
    FULL: "{host} takes no more from here: the trip is full, or you've added a lot to it.",
    NOT_ALLOWED: "You can only view this trip now, so nothing was changed.",
    UNSURE: "{host} isn't answering, so your change may not have been saved.",
    PAUSED: "{host} isn't taking changes to this trip right now. Nothing was changed.",
    BUSY: "That's a lot of changes in a short time. Nothing was changed. Try again later.",
    GONE: "This trip is no longer shared with you, so nothing was changed.",
    OFF: "This trip can't be changed right now. Open it to see why.",
}
_WAIT = "This trip is being updated. Nothing was changed. Try again in a moment."


class NotSaved(Exception):
    """Told to the person. The copy is as the host last sent it. `unsure`: the host may have
    made the change all the same. `there`: the item an id was used for before (REUSED).
    `gone`: that item isn't on the trip any more."""

    def __init__(self, why: str, host: str = "", text: str | None = None, *,
                 there: str | None = None):
        super().__init__(text or _SAYS[why].format(host=host))
        self.why, self.status, self.there = why, STATUS[why], there
        self.unsure, self.gone = why == UNSURE, False


# --------------------------------------------------------------------------- may they
def open_now(session: Session, user, trip, link: LinkedTrip | None = None, loaded=None) -> bool:
    """Is it worth offering to change the timeline: may they, and does asking the host
    make sense?"""
    if not scope.edits_through_host(session, user, trip, loaded) or not linked_trips.joining():
        return False
    link = link or linked_trips.of(session, trip)
    return link is not None and link.state in (linked_trips.OK, linked_trips.UNREACHABLE)


def _origins(session: Session, link: LinkedTrip, kind: str):
    return session.query(Origin).filter(
        Origin.user_id == link.user_id, Origin.via == linked_trips.VIA,
        Origin.server_id == link.host_server_id, Origin.kind == kind)


def versions(session: Session, trip) -> dict[str, str]:
    """{item id: the version a change to it names}, for a page's buttons and forms."""
    link = linked_trips.of(session, trip)
    if link is None or not link.editing:
        return {}
    ids = session.query(TripActivity.id).filter(TripActivity.trip_id == trip.id)
    return {o.local_id: o.version for o in _origins(session, link, "activity").filter(
        Origin.local_id.in_(ids)) if o.version}


# --------------------------------------------------------------------------- what they typed
def _bad(text: str) -> NotSaved:
    return NotSaved(INVALID, text=text)


def _typed(kind: str, sent: dict, old: dict, *, form: bool) -> dict[str, str | None]:
    """{field: its new text, or None when cleared}: the fields that differ from the copy.
    `form`: from an input that shows no time it can't express, so an empty one is not a
    cleared one."""
    fields, out = FIELDS[kind], {}
    keys = fields.always + fields.booking + fields.notes
    for key, value in sent.items():
        if key not in keys and (not value or value == old.get(key)):
            continue                     # nothing in it, or left from the type it had
        if key not in keys:
            raise _bad(f"This kind of item has no field called {key[:40]!r}.")
        if value is not None and not isinstance(value, (str, int, float)):
            raise _bad(f"{key}: expected text.")
        text = "" if value is None else str(value).encode("utf-8", "ignore").decode()
        lines = key in ("notes", "text")
        most = TEXT_MAX if lines else LINE_MAX
        if text == old.get(key):
            continue
        if len(text) > most * 2:
            raise _bad(f"That's too long: a field can have {most:,} characters.")
        text = link_client._text(text, len(text), lines=lines) or ""
        if text == (old.get(key) or ""):
            continue
        if not text:
            if form and key in TIMES and not _shown(old[key]):
                continue
            out[key] = None
            continue
        if len(text) > most:
            raise _bad(f"That's too long: a field can have {most:,} characters.")
        if key in TIMES:
            text = _time(text)
        elif key == "mapLink" and not (_HTTP.match(text) and " " not in text):
            raise _bad("A map link starts with https://.")
        elif key == "sourceLink" and OTHER_LINK.match(text):
            raise _bad("A source link starts with https://.")
        out[key] = text
    return out


def _shown(value: str) -> bool:
    return proposals.is_day(value) or proposals.parse_local(value[:16]) is not None and (
        len(value) in (16, 19))


def _time(text: str) -> str:
    """A date, or a local time to the minute."""
    text = moment(text) or ""
    if len(text) == 19:
        text = text[:16]
    if len(text) not in (10, 16) or not year_ok(text):
        raise _bad("That date or time can't be read.")
    return text


def _lookups(kind: str, sent: dict, old: dict) -> tuple[dict, list[dict]]:
    """(what the changed fields' own link fills in, where the changed text is). Asks the
    services this server uses for an item of its own, about nothing but what was typed."""
    from app.trips.enrich import enrich_activity_values
    after = {k: v for k, v in {**old, **sent}.items() if v}
    # Moved to another field, a text of the host's is still the host's. So is a link that
    # counts only because the one in front of it was cleared.
    theirs = set(old.values())
    mine = {k: v for k, v in sent.items() if v and v not in theirs}
    link = _maps_link(after)
    pasted = link and link == _maps_link({k: mine.get(k) for k in ("mapLink", "sourceLink")})
    try:
        if pasted:
            keys = FIELDS[kind].always + FIELDS[kind].notes
            for key, value in enrich_activity_values(kind, after).items():
                if value and key in keys and not after.get(key):
                    sent = {**sent, key: str(value)[:LINE_MAX]}
        mine = {k: v for k, v in sent.items() if v and v not in theirs}
        geo = geo_svc.locate_activity(kind, mine) if mine else None
    except Exception:                    # noqa: BLE001 - as on any save, a pin can wait
        log.info("couldn't look up a place for a linked trip")
        return sent, []
    points = [{"role": p["role"], "label": (p.get("label") or "")[:1000],
               "lat": p["lat"], "lon": p["lon"],
               "source": "link" if pasted and (kind == "drive" or p["source"] == "link")
               else "text"} for p in (geo or {}).get("points") or []]
    return sent, points if len(points) <= 50 else []


# --------------------------------------------------------------------------- one change
@dataclass
class Change:
    """In this server's terms; `None` is "as it was"."""
    action: str = "change"               # add | change | lock | unlock | withdraw
    kind: str | None = None
    values: dict | None = None           # the whole item's, as its form has them
    form: bool = False                   # `values` come from the web's form
    travelers: list | None = None        # [] = everyone
    proposed: tuple[str, str | None] | None = None
    cancelled: bool | None = None
    reason: str | None = None
    unlock: bool = False
    version: str | None = None           # what the person was looking at
    request_id: str | None = None
    item: dict = field(default_factory=dict)          # filled in here: what is sent
    again: dict | None = None            # a request as it was sent before, for its answer
    before_asking: Callable[[dict], object] | None = None    # gets the request


def _tags(session: Session, link: LinkedTrip, trip, ids: list, a) -> list[str] | None:
    """The host's names for these people, or None when nothing changed."""
    roster = who.roster_ids(session, trip.id)
    try:
        chosen = {int(i) for i in ids}
    except (TypeError, ValueError):
        raise _bad("Pick people who are on this trip.") from None
    if not chosen <= set(roster):
        raise _bad("Pick people who are on this trip.")
    chosen = set() if chosen == set(roster) else chosen
    now = {row[0] for row in session.query(TripActivityTraveler.traveler_id).filter(
        TripActivityTraveler.activity_id == a.id)} if a is not None else set()
    if chosen == now:
        return None
    refs = {int(o.local_id): o.origin_id for o in _origins(session, link, "person").filter(
        Origin.local_id.in_([str(i) for i in chosen]))}
    mine = [i for i in chosen if i not in refs]
    if mine and link.you and len(mine) == 1:
        refs[mine[0]] = link.you
    if len(refs) != len(chosen):
        raise _bad("Pick people who are on this trip.")
    return sorted(refs.values())


def _prepare(session: Session, link: LinkedTrip, trip, a, change: Change) -> tuple[dict, str]:
    """(the item as the copy has it, its kind afterwards), with `change.item` begun."""
    old = dict(a.values or {}) if a is not None else {}
    kind = change.kind or (a.type if a is not None else None)
    if kind not in FIELDS:
        raise _bad("Choose a type for this item.")
    if a is None or kind != a.type:
        change.item["type"] = kind
    if change.values is not None:
        keys = FIELDS[kind].always + FIELDS[kind].booking + FIELDS[kind].notes
        whole = {**dict.fromkeys(k for k in old if k in keys), **change.values}
        changed = _typed(kind, whole, old, form=change.form)
        if changed:
            change.item["values"] = changed
    if change.travelers is not None:
        refs = _tags(session, link, trip, change.travelers, a)
        if refs is not None:
            change.item["for"] = refs
    if change.proposed is not None:
        start, end = change.proposed
        change.item["proposed"] = {"start": _time(start), **({"end": _time(end)} if end else {})}
    if change.cancelled is not None and change.cancelled != (
            a is not None and proposals.is_cancelled(a)):
        change.item["cancelled"] = change.cancelled
        if change.cancelled:
            change.item["reason"] = link_client._name(change.reason, proposals.REASON_MAX)
    return old, kind


def _claim(link_id: str) -> str:
    """One exchange at a time for each trip, so an answer to an older question can't be
    written over this one's."""
    until = time.monotonic() + CLAIM_WAIT
    while True:
        with db.SessionLocal() as session:
            token = linked_trips._claim(session, link_id)
        if token is not None:
            return token
        if time.monotonic() > until:
            raise NotSaved(BUSY, text=_WAIT)
        time.sleep(0.1)


def _let_go(link_id: str, token: str, **values) -> None:
    """Give the claim back. The next look at the trip asks the host how things are."""
    with db.SessionLocal() as session:
        link = linked_trips._hold(session, link_id, token)
        if link is not None:
            linked_trips._release(link)
            for key, value in {"tried_at": None, **values}.items():
                setattr(link, key, value)
            session.commit()


def _ask(host_url: str, credential: str, body: dict) -> link_client.Edited:
    began = time.monotonic()
    try:
        return link_client.edit(host_url, credential, body)
    except HostError as ex:
        # The same request, so if only its answer was lost nothing happens twice.
        if ex.code != link_client.UNREACHABLE or time.monotonic() - began > SOON:
            raise
        lost = ex.sent
    try:
        return replace(link_client.edit(host_url, credential, body), lost=lost)
    except HostError as ex:
        ex.sent, ex.lost = ex.sent or lost, lost
        raise


def _in_turn(user_id: str, *asked) -> link_client.Edited:
    """`_ask`, in one of the two places a person has. A refresh of theirs may hold one for
    a moment, so this waits a little."""
    until = time.monotonic() + CLAIM_WAIT
    while True:
        try:
            with linked_trips._turn(user_id):
                return _ask(*asked)
        except linked_trips._NoTurn:
            if time.monotonic() > until:
                raise HostError(link_client.CROWDED) from None
        time.sleep(0.1)


def _not_answered(link_id: str, token: str, host: str, ex: HostError) -> NotSaved:
    if ex.code in (link_client.CROWDED, link_client.BUSY):
        _let_go(link_id, token)
        return NotSaved(BUSY, host, _WAIT if ex.code == link_client.CROWDED else None)
    if ex.code in (link_client.FAILED, link_client.LATER, link_client.BAD_ANSWER,
                   link_client.TOO_LARGE, link_client.NEWER):
        _let_go(link_id, token)          # it is there; whether it saved anything isn't known
        return NotSaved(UNSURE, host, f"{host} had a problem, so your change may not have been "
                                      "saved.")
    with db.SessionLocal() as session:
        came = linked_trips._failed(session, link_id, token, ex)
    if came == "ended":
        return NotSaved(GONE, host)
    if came == "refused":
        return NotSaved(OFF, host)
    if ex.code in (link_client.UNREACHABLE, link_client.TIMEOUT):
        with db.SessionLocal() as session:
            session.query(LinkedTrip).filter(LinkedTrip.id == link_id).update(
                {"tried_at": None}, synchronize_session=False)
            session.commit()
        return NotSaved(UNSURE, host)
    return NotSaved(PAUSED, host)


def send(session: Session, user, trip_id: str, change: Change,
         activity_id: str | None = None) -> str:
    """Ask the host to make this change, and bring the copy up to date with its answer.
    Returns the item's id here. The caller has checked `scope.edits_through_host`, and
    `session` holds no connection while the host is asked; what it had read is read again
    afterwards."""
    trip = scope.linked_trip_or_none(session, user, trip_id)
    link = linked_trips.of(session, trip) if trip is not None else None
    if link is None or not scope.edits_through_host(session, user, trip):
        raise NotSaved(GONE)
    host = link_client.host_name(link.host_url)
    if not open_now(session, user, trip, link):
        raise NotSaved(OFF, host)
    body = {"id": change.request_id if re.fullmatch(r"[A-Za-z0-9_-]{16,64}",
                                                    change.request_id or "")
            else secrets.token_urlsafe(24), "action": change.action}
    a = None
    if change.action != "add":
        a = session.get(TripActivity, activity_id or "", populate_existing=True)
        origin = _origins(session, link, "activity").filter(
            Origin.local_id == activity_id).one_or_none()
        if a is None or a.trip_id != trip.id or origin is None or not origin.version:
            raise NotSaved(MISSING, host)
        body |= {"ref": origin.origin_id, "version": origin.version}
    if change.again is not None:
        body = change.again
    elif change.action in ("add", "change"):
        old, kind = _prepare(session, link, trip, a, change)
        change.item.setdefault("values", {}) if a is None else None
        if not change.item:
            return a.id                  # nothing differs from how it is
    if a is not None and change.version and change.version != body["version"]:
        raise NotSaved(STALE, host)
    if change.action == "withdraw" and change.unlock:
        body["unlock"] = True
    user_id = link.user_id
    try:
        linked_trips._count(linked_trips.edit_limiter, user_id)
    except linked_trips.Refused:
        raise NotSaved(BUSY, host) from None
    link_id, host_url, credential = link.id, link.host_url, linked_trips._credential(link)
    if credential is None:
        raise NotSaved(OFF, host)
    session.rollback()                   # nothing is held while others are asked

    if change.item:
        if change.item.get("values"):
            change.item["values"], points = _lookups(kind, change.item["values"], old)
            if points:
                change.item["points"] = points
        body["item"] = change.item
    if change.before_asking is not None:
        change.before_asking(body)
    token = _claim(link_id)
    try:
        said = _in_turn(user_id, host_url, credential, body)
    except HostError as ex:
        why = _not_answered(link_id, token, host, ex)
        # A "no" says nothing about the same request sent a moment before.
        why.unsure = getattr(ex, "lost", False) or why.unsure and ex.sent
        raise why from None
    if said.refused == NOT_ALLOWED:
        _let_go(link_id, token, etag=None, editing=False, costs=None)
    elif said.trip is None:
        _let_go(link_id, token)
    else:
        with db.SessionLocal() as other:
            came = linked_trips._store(other, link_id, token, said.trip, said.etag)
        if came != "updated":            # they left meanwhile, or it was no copy of this trip
            raise NotSaved(UNSURE, host, f"{host} answered, but the copy here couldn't be "
                                         "updated. Open the trip again to see how it is.")
    session.expire_all()
    link = session.get(LinkedTrip, link_id)
    local = _origins(session, link, "activity").filter(
        Origin.origin_id == said.ref).one_or_none() if link is not None and said.ref else None
    if said.refused is not None:
        why = NotSaved(said.refused, host, there=local.local_id if local is not None else None)
        why.unsure = said.lost and said.refused != REUSED
        why.gone = said.refused == REUSED and said.ref is not None and local is None
        raise why
    if local is None:                    # made, and deleted on the host since
        raise NotSaved(MISSING, host)
    return local.local_id


def new_request() -> str:
    """The id a form keeps for as long as it is open."""
    return secrets.token_urlsafe(24)

