"""Run·dere — the document a linked trip's server reads (SPEC-14 §4, D-274).

An allow-list: each field is named here and in schemas/link/v1/trip.schema.json,
and nothing serialises a row. `app/trip_outgoing.py` decides what an item's own
fields and pins may say, by the rules a trip file follows (SPEC-13 §7.6).

- **`details`** adds item notes, booking references, whole Note items and an item's
  cancellation reason. The trip's own notes and reason don't cross at all yet.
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
from functools import lru_cache
from pathlib import Path

import jsonschema
from sqlalchemy.orm import Session

from app import scope, server_identity
from app.archive import _s
from app.models import TravelerIdentity, TripTraveler
from app.trip_links import MAX_ITEMS, MAX_TAGS, NAME_MAX
from app.trip_outgoing import FIELDS, TIMES, Pins, day, values_for, year_ok
from app.trips import proposals, who

VERSION = 1
MAX_BYTES = 5 * 1024 * 1024              # what a guest's server accepts (§7)
MAX_PEOPLE = 200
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


def person_ref(link, traveler_id: int) -> str:
    """Keyed by the link's own id, which the guest never sees."""
    return hmac.new(link.id.encode(), str(traveler_id).encode(), hashlib.sha256).hexdigest()[:32]


def header(trip) -> dict:
    """The trip's name and dates: all an invitation shows."""
    start, end = day(trip.start_date), day(trip.end_date)
    return {"name": " ".join(trip.name.split())[:200] or "Trip",
            "start_date": start if year_ok(start) else None,
            "end_date": end if year_ok(end) else None}


def document(session: Session, link, trip) -> dict:
    notes = booking = bool(link.details)
    items = [a for a in scope.linked_activities(session, trip)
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
    return {
        "version": VERSION, "server_id": server_identity.server_id(),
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


def encode(doc: dict) -> tuple[bytes, str]:
    """(the bytes to send, their ETag). The tag is of what is sent and nothing
    else, so a change the guest may not see doesn't show in it either."""
    data = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(data) > MAX_BYTES:
        raise TooLarge
    return data, f'"{hashlib.sha256(data).hexdigest()[:32]}"'
