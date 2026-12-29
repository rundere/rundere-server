"""Run·dere — a change to a trip here, made by its traveller on another server: the
host's side (SPEC-14 §9). app/link_routes.py takes the request, app/linked_edits.py on
the other server sends it.

The host decides. What arrives is hostile until this module has taken it apart:

- **Who.** Only a traveller's link, while that person is on the roster: they get what a
  traveller with an account here has (D-199), less what §9 leaves out. There is no
  delete, no trip name or dates, no people and no sharing, because there is no code for it.
- **What.** schemas/link/v1/edit.schema.json, then the fields of the item's type from
  app/trip_outgoing.py: what may leave this server is what may come back. A change names
  only what changes, so whatever the other server wasn't sent, or was sent cut short, stays.
- **Which.** An item is looked up in the document this link reads, a person among its
  people. A reference to anything else is the same answer as one to nothing.
- **Nothing is looked up for it.** No link is opened and nothing is geocoded or routed.
  Pins are positions the other server found, checked for range. One it found through a
  link is kept as such, so a viewer who isn't sent the link doesn't get it either.

**One at a time.** The trip's lock, then the link's row, are taken before anything is
read, and held until the change is written. Removing the link or its traveller therefore
comes before a change, which is then refused, or after it.

**Once.** `trip_link_edits` gets its row in the same transaction. The same request again
finds it and is told how things are now.
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

import jsonschema
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app import (archive_read, link_client, link_costs, link_payload, scope, server_identity,
                 trip_links)
from app.models import TripActivity, TripLink, TripLinkEdit, TripTraveler
from app.trip_outgoing import FIELDS, OTHER_LINK, TEXT_MAX, TIMES, _HTTP, year_ok
from app.trips import geo as geo_svc
from app.trips import proposals, who
from app.trips.types import _maps_link

log = logging.getLogger("rundere.links")

MAX_BODY = 256 * 1024                    # two long texts, in any script
MAX_ITEMS = 1500                         # of trip_links.MAX_ITEMS: the owner needs the rest
MAX_BYTES = 4 * 1024 * 1024              # likewise of link_payload.MAX_BYTES
MAX_TAGS = 4000                          # and of trip_links.MAX_TAGS, or their links would stop
MAX_ADDED = 500                          # items one traveller can add to a trip, in a year
MAX_A_DAY = 1000                         # changes they can make to it
NOBODY = -1                              # a traveller's id that is never given out
GUEST = "guest"                          # a pin's `source`: found there, from the item's text
_JSON = archive_read.Limits(max_json=MAX_BODY, max_values=2000)
_SCHEMA = Path(__file__).resolve().parent.parent / "schemas" / "link" / "v1" / "edit.schema.json"

# Codes. The other server has its own words for them; nothing of this one's goes along.
INVALID = "invalid"                      # not a change as the schema and the type describe it
NOT_ALLOWED = "not_allowed"              # not a traveller's link
NOT_NOW = "not_now"                      # the item's state forbids it (proposals.NotAllowed)
FULL = "full"                            # one of the limits above
STALE = "stale"                          # the item is not the version named
MISSING = "missing"                      # nor is it there
REUSED = "reused"                        # this request id was another change
STATUS = {INVALID: 422, NOT_NOW: 422, FULL: 422, NOT_ALLOWED: 403,
          STALE: 409, MISSING: 409, REUSED: 409}


class Refused(Exception):
    """`current`: the trip as this link reads it, for the answer to carry. `ref`: the item
    that this link's request id was used for."""

    def __init__(self, code: str, current: bytes | None = None, etag: str | None = None,
                 ref: str | None = None):
        super().__init__(code)
        self.code, self.current, self.etag, self.ref = code, current, etag, ref


class Ended(Exception):
    pass


class Paused(Exception):
    pass


class TooMany(Exception):
    pass


@lru_cache(maxsize=1)
def _validator() -> jsonschema.Draft202012Validator:
    return jsonschema.Draft202012Validator(json.loads(_SCHEMA.read_text(encoding="utf-8")))


def read(raw: bytes) -> dict:
    """The change in a request's body, as the schema describes one."""
    try:
        body = archive_read.parse_json(raw, _JSON)
    except archive_read.BadArchive:
        raise Refused(INVALID) from None
    fits(body)
    return body


def fits(body) -> None:
    if next(_validator().iter_errors(body), None) is not None:
        raise Refused(INVALID)


def may_edit(session: Session, link, trip) -> bool:
    """Does this link change the trip? The one rule, for what is sent and for what is
    taken. Not while the person waits for the trip's owner (SPEC-16 §6): they are only a
    name on it until then, also with a link from before they had an account."""
    return link.role == trip_links.TRAVELLER and session.query(TripTraveler.traveler_id).filter(
        TripTraveler.trip_id == trip.id, TripTraveler.traveler_id == link.traveler_id,
        scope.open_roster()).first() is not None


def _now() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------- what may come in
def _fields(kind: str) -> set[str]:
    fields = FIELDS.get(kind)
    return set(fields.always + fields.booking + fields.notes) if fields else set()


def _values(kind: str, sent: dict) -> dict:
    """{field: its text, or None to clear it}. Refused rather than mended: the person is
    there to be told, and a value left out quietly would look saved."""
    fields, out = _fields(kind), {}
    for key, value in sent.items():
        if key not in fields:
            raise Refused(INVALID)
        if value is not None and key in TIMES:
            if not (proposals.is_day(value) or proposals.parse_local(value)) or not year_ok(value):
                raise Refused(INVALID)
        elif value is not None:
            value = link_client._text(value, TEXT_MAX, lines=key in ("notes", "text"))
            if value and (key == "mapLink" and not (_HTTP.match(value) and " " not in value)
                          or key == "sourceLink" and OTHER_LINK.match(value)):
                raise Refused(INVALID)
        out[key] = value
    return out


def _where(kind: str, new: dict, points: list[dict], *, old_kind: str | None = None,
           old: dict | None = None, old_geo: dict | None = None) -> dict | None:
    """`geo` for the new values, without looking anything up: what was found for text that
    is still the same stays, the other server's positions stand for the rest, and what
    neither has is missing, as when a geocoder doesn't answer."""
    old = old or {}
    spec = geo_svc._POINTS.get(kind)
    if not spec:
        return None
    key = geo_svc.fingerprint(kind, new)
    if old_kind and geo_svc.fingerprint(old_kind, old) == key:
        return old_geo
    link = _maps_link(new)
    same_link = kind == old_kind and _maps_link(old) == link
    before = (old_geo or {}).get("points") or []

    def found(p: dict, label: str | None) -> dict:
        label = label or link_client._name(p["label"], 1000)
        return geo_svc._point(p["role"], label, p["lat"], p["lon"],
                              "link" if p["source"] == "link" else GUEST)

    if kind == "drive" and link and not same_link and points:
        out = [found(p, None) for p in points]                  # the new link's own stops
    else:
        out, given = [], {p["role"]: p for p in points}
        for role, tried in spec:
            text = geo_svc._query(kind, role, tried, new)
            stays = next((p for p in before if p["role"] == role), None) if (
                kind == old_kind and text == geo_svc._query(kind, role, tried, old)) else None
            if stays and same_link:
                out.append(stays)
            elif role in given and (text or link):
                out.append(found(given[role], text))
            elif stays and stays.get("source") not in (None, "link"):
                out.append(stays)
        if same_link and out == [p for p in before if p["role"] != "via"]:
            out = before                                        # a drive's other stops too
    named = {role for role, tried in spec
             if geo_svc._query(kind, role, tried, new) or link and len(spec) == 1}
    whole = bool(out) and {p["role"] for p in out} >= named
    geo = {"points": out, "key": key, "complete": whole, "at": geo_svc._now()}
    if before and out == before and (old_geo or {}).get("route"):
        geo["route"] = old_geo["route"]
    return geo


def _people(session: Session, link, trip, refs: list[str]) -> list[int]:
    roster = {link_payload.person_ref(link, tid): tid for tid in who.roster_ids(session, trip.id)}
    if not set(refs) <= roster.keys():
        raise Refused(INVALID)
    return [roster[r] for r in refs]


# --------------------------------------------------------------------------- the change
def _write(session: Session, link, trip, body: dict, a: TripActivity | None) -> tuple:
    """(the item, what happened to it, in one word). The steps and their order are
    api_v1's for someone with an account."""
    item, action, by = body.get("item") or {}, body["action"], who.author(link.traveler_id)
    if action == "lock":
        proposals.lock(a)
        return a, "locked"
    if action == "unlock":
        proposals.unlock(a, by=by)
        return a, "unlocked"
    if action == "withdraw":
        proposals.withdraw(a, unlock_first=bool(body.get("unlock")), by=by)
        return a, "withdrew"

    kind = item.get("type", a.type if a is not None else None)
    if kind not in FIELDS:
        raise Refused(INVALID)
    sent, points = _values(kind, item.get("values", {})), item.get("points", [])
    if a is None:
        done, values = "added", {k: v for k, v in sent.items() if v}
        a = TripActivity(trip_id=trip.id, type=kind, values=values,
                         starts_at=values.get("when", ""), geo=_where(kind, values, points))
    else:
        done, old, old_kind = "changed", dict(a.values or {}), a.type
        if kind != old_kind:
            # Only what they know of the old type goes: a field no other server is told
            # about isn't theirs to drop.
            before = _fields(old_kind) - _fields(kind)
            kept = {k: v for k, v in old.items() if k not in before}
        else:
            kept = old
        values = {k: v for k, v in {**kept, **sent}.items() if v is not None}
        if sent or kind != old_kind:
            a.geo = _where(kind, values, points, old_kind=old_kind, old=old, old_geo=a.geo)
            a.type, a.values = kind, values
            if "when" in sent:
                a.starts_at = values.get("when", "")
    if "proposed" in item:
        start, end = item["proposed"]["start"], item["proposed"].get("end")
        if not (year_ok(start) and year_ok(end)):
            raise Refused(INVALID)
        proposals.propose(a, start, end, by=by)
        done = done if done == "added" or sent else "proposed"
    if "cancelled" in item:
        if item["cancelled"]:
            proposals.cancel(a, by=by, reason=link_client._name(item.get("reason"), 300))
        else:
            proposals.restore(a)
        done = "cancelled" if item["cancelled"] else "restored"
    session.add(a)
    session.flush()
    if "for" in item:
        who.set_travelers(session, a.id, trip.id, _people(session, link, trip, item["for"]))
    return a, done


def _limits(session: Session, link, trip, action: str) -> None:
    # By person, not by link: whoever leaves and is invited again goes on where they were.
    mine = session.query(TripLinkEdit).filter(TripLinkEdit.trip_id == trip.id,
                                              TripLinkEdit.traveler_id == link.traveler_id)
    if mine.filter(TripLinkEdit.at > _now() - timedelta(days=1)).count() >= MAX_A_DAY:
        raise TooMany
    if action == "add" and (
            mine.filter(TripLinkEdit.action == "added").count() >= MAX_ADDED
            or session.query(TripActivity).filter(
                TripActivity.trip_id == trip.id).count() >= MAX_ITEMS):
        raise Refused(FULL)


def _tags(doc: dict) -> int:
    return sum(len(i["for"]) for i in doc["timeline"])


def _read_as(session: Session, link, trip, server_id: str, costs: bool) -> tuple[dict, bytes, str]:
    doc = link_payload.document(session, link, trip, server_id=server_id, editing=True,
                                costs=costs)
    return doc, *link_payload.encode(doc)


def _size(doc: dict, data: bytes) -> int:
    """Of the trip without its costs, which take only the room it leaves (D-298)."""
    return len(data) - (link_costs.size(doc["costs"]) if "costs" in doc else 0)


def apply(session: Session, link_id: str, body: dict, *, costs: bool = False
          ) -> tuple[str, bytes, str]:
    """(the item's reference, the trip as it is now, its ETag). Commits. After an
    exception the caller rolls back. `costs`: the other server reads them, so the answer has
    them as a refresh would."""
    trip_id = session.query(TripLink.trip_id).filter(TripLink.id == link_id).scalar()
    digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    server_id = server_identity.server_id(session)
    session.rollback()                   # what is read from here on is read under the locks
    if not trip_links.lock(session, trip_id) or not session.query(TripLink).filter(
            TripLink.id == link_id, TripLink.ended_at.is_(None), TripLink.trip_id == trip_id
            ).update({"trip_id": trip_id}, synchronize_session=False):
        raise Ended
    link = session.get(TripLink, link_id, populate_existing=True)
    trip = trip_links.open_trip(session, link)
    if trip is None:
        raise Paused
    if not may_edit(session, link, trip):
        raise Refused(NOT_ALLOWED)

    # Before the document: someone here may be saving the same item, and what is compared
    # has to be what is written to.
    a = session.query(TripActivity).filter_by(id=body["ref"], trip_id=trip_id).populate_existing(
        ).with_for_update().one_or_none() if body["action"] != "add" else None
    doc, data, etag = _read_as(session, link, trip, server_id, costs)
    known = session.query(TripLinkEdit).filter_by(link_id=link_id,
                                                  request_id=body["id"]).one_or_none()
    if known is not None:                # the answer to the first one was lost
        if known.body_hash != digest:
            raise Refused(REUSED, data, etag, known.activity_id)
        link_payload.check(doc)
        return known.activity_id, data, etag
    _limits(session, link, trip, body["action"])
    if body["action"] != "add":
        item = next((i for i in doc["timeline"] if i["ref"] == body["ref"]), None)
        if a is None or item is None:
            raise Refused(MISSING, data, etag)
        if item["version"] != body["version"]:
            raise Refused(STALE, data, etag)
    size, tags = _size(doc, data), _tags(doc)
    try:
        a, done = _write(session, link, trip, body, a)
    except proposals.NotAllowed:
        raise Refused(NOT_NOW) from None
    except ValueError:                   # an end before its start
        raise Refused(INVALID) from None
    session.add(TripLinkEdit(link_id=link_id, request_id=body["id"], body_hash=digest,
                             trip_id=trip_id, activity_id=a.id, traveler_id=link.traveler_id,
                             action=done))
    session.flush()
    ref = a.id
    try:
        doc, data, etag = _read_as(session, link, trip, server_id, costs)
    except link_payload.TooLarge:
        raise Refused(FULL) from None
    if _size(doc, data) > max(MAX_BYTES, size) or _tags(doc) > max(MAX_TAGS, tags):
        raise Refused(FULL)
    link_payload.check(doc)
    session.commit()
    return ref, data, etag


# --------------------------------------------------------------------------- who changed what
_DID = {"added": "Added", "changed": "Changed", "proposed": "Moved", "cancelled": "Cancelled",
        "restored": "Restored", "locked": "Locked in", "unlocked": "Unlocked",
        "withdrew": "Proposed time dropped"}


def last(session: Session, trip) -> dict[str, dict]:
    """{item id: its latest change from another server}, for the people who edit the trip
    here."""
    rows = session.query(TripLinkEdit).filter(TripLinkEdit.trip_id == trip.id).order_by(
        TripLinkEdit.at, TripLinkEdit.id).all()
    if not rows:
        return {}
    from app.models import TravelerIdentity
    names = dict(session.query(TravelerIdentity.id, TravelerIdentity.display_name).join(
        TripTraveler, TripTraveler.traveler_id == TravelerIdentity.id).filter(
        TripTraveler.trip_id == trip.id).all())
    return {r.activity_id: {"did": _DID.get(r.action, "Changed"), "at": r.at,
                            "by": names.get(r.traveler_id, "someone who was on the trip")}
            for r in rows}


_BY = (TripActivity.proposed_by, TripActivity.cancelled_by)


def credited(session: Session, traveler_id: int, trip_id: str | None = None) -> bool:
    """Is this person named as who changed something here? Then they can't be deleted: the
    next traveller could get their id on SQLite, and be credited with it. `trip_id`: only there."""
    def on(model):
        return () if trip_id is None else (model.trip_id == trip_id,)
    return bool(session.query(TripLinkEdit.id).filter(
        TripLinkEdit.traveler_id == traveler_id, *on(TripLinkEdit)).first()
        or session.query(TripActivity.id).filter(
        or_(*(column == who.author(traveler_id) for column in _BY)), *on(TripActivity)).first())


def uncredit(session: Session, traveler_id: int) -> None:
    """For someone an admin deleted all the same: what they did stays, as somebody's."""
    session.query(TripLinkEdit).filter(TripLinkEdit.traveler_id == traveler_id).update(
        {"traveler_id": NOBODY}, synchronize_session=False)
    for column in _BY:
        session.query(TripActivity).filter(column == who.author(traveler_id)).update(
            {column: who.author(None)}, synchronize_session=False)


def tidy(session: Session) -> None:
    session.query(TripLinkEdit).filter(
        TripLinkEdit.at <= _now() - timedelta(days=trip_links.REMEMBER_DAYS)).delete(
        synchronize_session=False)
