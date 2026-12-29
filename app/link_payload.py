"""Run·dere — the document a linked trip's server reads (SPEC-14 §4, D-274).

An allow-list: each field is named here and in schemas/link/v1/trip.schema.json,
and nothing serialises a row. `app/trip_outgoing.py` decides what an item's own
fields and pins may say, by the rules a trip file follows (SPEC-13 §7.6).

- **`details`** adds item notes, booking references, whole Note items and an item's
  cancellation reason.
- **`editing`** (§9), only for a traveller's link whose server asked for it: proposed times
  and items that are only proposed, the trip's own notes and cancellation reason, and each
  item's `version`. An older guest server never asks, and gets what it always got.
- **`costs`** (D-298), only with `editing` and only for a server that asked for them too:
  the costs this person is part of (app/link_costs.py).
- **References.** A trip's and an item's are their row ids, random and useless
  without a credential or an account. A traveller's id is a small number that means
  the same person on every trip here, so theirs is a keyed digest: steady for this
  link, and nothing to compare with another's.
- **Checked before it is sent.** A document the schema refuses isn't sent.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
from functools import lru_cache
from pathlib import Path

import jsonschema
from sqlalchemy.orm import Session

from app import link_costs, scope
from app.archive import _s
from app.models import TravelerIdentity, TripTraveler, User
from app.trip_links import MAX_ITEMS, MAX_TAGS, NAME_MAX
from app.trip_outgoing import (FIELDS, TEXT_MAX, TIMES, Pins, day, moment, values_for,
                               year_ok)
from app.trips import proposals, who

log = logging.getLogger("rundere.links")

VERSION = 1
MAX_BYTES = 5 * 1024 * 1024              # what a guest's server accepts (§7)
MAX_PEOPLE = 200
# What a guest's server adds to its request when it can edit (§9). A host that doesn't know
# it answers as before, and one that does ignores it for a viewer. Words with commas and no
# spaces: the first hosts that took changes compare each one as it stands.
ACCEPTS, EDITING, COSTS = "Rundere-Accepts", "editing", "costs"
_SCHEMA = Path(__file__).resolve().parent.parent / "schemas" / "link" / "v1" / "trip.schema.json"


class TooLarge(Exception):
    pass


class Refused(Exception):
    """The document doesn't fit its own schema: a bug, or a row nobody expected.
    Carries no values."""


@lru_cache(maxsize=1)
def _validator() -> jsonschema.Draft202012Validator:
    return jsonschema.Draft202012Validator(json.loads(_SCHEMA.read_text(encoding="utf-8")))


def check(doc: dict) -> None:
    if next(_validator().iter_errors(doc), None) is not None:
        raise Refused


def accepts(header: str | None) -> set[str]:
    return {word.strip() for word in (header or "").split(",")}


def costs_fit(block: dict) -> bool:
    """For the guest's server, which goes without costs that don't fit and keeps the trip."""
    schema = _validator().schema["properties"]["costs"]
    return next(jsonschema.Draft202012Validator(schema).iter_errors(block), None) is None


def person_ref(link, traveler_id: int) -> str:
    """Keyed by the link's own id, which the guest never sees."""
    return hmac.new(link.id.encode(), str(traveler_id).encode(), hashlib.sha256).hexdigest()[:32]


def header(trip) -> dict:
    """The trip's name and dates: all an invitation shows."""
    start, end = day(trip.start_date), day(trip.end_date)
    return {"name": " ".join(trip.name.split())[:200] or "Trip",
            "start_date": start if year_ok(start) else None,
            "end_date": end if year_ok(end) else None}


def version(item: dict) -> str:
    """The name of an item's present state, for a change to give back (§9). Of what this
    link is sent of it and nothing else, so it can't tell that something hidden changed.
    Without `geo`: a pin the host finds later is no reason to refuse someone's change."""
    said = {k: v for k, v in item.items() if k not in ("ref", "geo", "version")}
    return hashlib.sha256(json.dumps(said, sort_keys=True).encode()).hexdigest()[:32]


def _proposed(a, people: dict[str, str]) -> dict | None:
    """A proposed time, and who proposed it: one of `people`, the server itself, or
    someone who isn't on the trip, about whom nothing is said."""
    start, end = moment(a.proposed_start), moment(a.proposed_end)
    if not start or not year_ok(start):
        return None
    return {"start": start, "end": end if year_ok(end) else None,
            "by": people.get(a.proposed_by or ""), "suggested": a.proposed_by is None}


def document(session: Session, link, trip, *, server_id: str, editing: bool = False,
             costs: bool = False) -> dict:
    """`server_id` is the caller's to read, before it takes a lock (app/server_identity.py)."""
    notes = booking = bool(link.details)
    items = [a for a in scope.linked_activities(session, trip, proposals_too=editing)
             if a.type in FIELDS and (notes or a.type != proposals.NOTE)]
    items.sort(key=lambda a: (a.starts_at or "", a.id))
    people = (session.query(TravelerIdentity.id, TravelerIdentity.display_name)
              .join(TripTraveler, TripTraveler.traveler_id == TravelerIdentity.id)
              .filter(TripTraveler.trip_id == trip.id).order_by(TravelerIdentity.id).all())
    if len(items) > MAX_ITEMS or len(people) > MAX_PEOPLE:
        raise TooLarge
    refs = {tid: person_ref(link, tid) for tid, _ in people}
    # Everyone is said as nobody (app/trips/who.py), also where the roster shrank to them.
    tagged = {aid: sorted({refs[t] for t in ids if t in refs})
              for aid, ids in who.activity_map(session, [a.id for a in items]).items()}
    tagged = {aid: on for aid, on in tagged.items() if len(on) < len(refs)}
    if sum(map(len, tagged.values())) > MAX_TAGS:
        raise TooLarge

    values = {a.id: values_for(a, notes=notes, booking=booking) for a in items}
    for said in values.values():
        for key in TIMES & said.keys():
            if not year_ok(said[key]):
                del said[key]
    pins = Pins(items, values)
    doc = {
        "version": VERSION, "server_id": server_id,
        "role": link.role, "details": bool(link.details),
        "trip": {"ref": trip.id, **header(trip), "cancelled": trip.cancelled_at is not None},
        "people": [{"ref": refs[tid], "name": (name or "").strip()[:NAME_MAX] or "Traveller",
                    "is_you": tid == link.traveler_id} for tid, name in people],
        "timeline": [{
            "ref": a.id, "type": a.type, "cancelled": proposals.is_cancelled(a),
            "cancel_reason": (_s(a.cancel_reason) or "")[:300] or None if notes else None,
            "values": values[a.id], "geo": pins.geo(a),
            # Empty: everyone on the trip.
            "for": tagged.get(a.id, []),
        } for a in items],
    }
    if editing:
        people = {who.author(tid): ref for tid, ref in refs.items()}
        people |= {uid: refs[tid] for uid, tid in session.query(User.id, User.traveler_id)
                   .filter(User.traveler_id.in_(refs))}
        doc["editing"] = True
        doc["trip"]["notes"] = (_s(trip.notes) or "").strip()[:TEXT_MAX] or None
        doc["trip"]["cancel_reason"] = ((_s(trip.cancel_reason) or "")[:300] or None
                                        if doc["trip"]["cancelled"] else None)
        for a, item in zip(items, doc["timeline"], strict=True):
            item["proposed"] = _proposed(a, people)
            item["version"] = version(item)
        if costs:
            block = link_costs.block(session, link, trip, refs, MAX_BYTES - len(_bytes(doc)))
            # Row by row it fits; so must the whole, or the trip would be refused with it.
            if block is not None and costs_fit(block):
                doc["costs"] = block
            elif block is not None:
                log.error("trip %s: its costs don't fit what another server reads", trip.id)
    return doc


def _bytes(doc: dict) -> bytes:
    return json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def encode(doc: dict) -> tuple[bytes, str]:
    """(the bytes to send, their ETag). The tag is of what is sent and nothing
    else, so a change the guest may not see doesn't show in it either."""
    data = _bytes(doc)
    if len(data) > MAX_BYTES:
        raise TooLarge
    return data, f'"{hashlib.sha256(data).hexdigest()[:32]}"'
