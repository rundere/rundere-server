"""Settling a capture that disagrees with a value corrected by hand (D-302).

A correction locks its field (D-13), so a newer capture that would change it is
a `conflict` for the person to judge (RULE-15). Their answer, per field:

- **mine**: the corrected value goes into the newer capture. It no longer
  changes the field, so nothing is overwritten and the lock carries on.
- **new**: the newer capture's value stands. The person let go of their
  correction, so that lock ends here.
- **typed**: they typed something else into the newer capture, which is a
  correction of its own: it stands, and it is protected from the next capture.

RULE-15 itself is unchanged: it still fires on any locked field nobody ruled on.
`new` and `typed` are kept on the review as `settled_fields`: {pointer: {"by",
"over"}}. `over` is the earlier value that was judged, so a ruling lapses if
that value is corrected again afterwards.

A key belongs to one capture (D-270), so every newer capture of a booking is
compared with the first one. `earlier` therefore adds the rulings made on the
approved captures in between, or the third email would ask the same question
again, or miss a correction typed into the second.
"""
from __future__ import annotations

import copy

from sqlalchemy.orm import Session

from app import scope
from app.config import settings
from app.models import TravelItem

MINE, NEW, TYPED = "mine", "new", "typed"


def value_at(payload: dict | None, pointer: str):
    """The value at a field pointer (routes._fields paths: object keys only)."""
    node = payload
    for token in pointer.split("/")[1:]:
        if not isinstance(node, dict):
            return None
        node = node.get(token)
    return node


def _set(payload: dict, pointer: str, value) -> None:
    *parents, leaf = pointer.split("/")[1:]
    node = payload
    for token in parents:
        if not isinstance(node.get(token), dict):
            node[token] = {}
        node = node[token]
    node[leaf] = copy.deepcopy(value)


def payload_of(item: TravelItem | None) -> dict:
    return ((item.extraction if item is not None else None) or {}).get("payload") or {}


def settled(item: TravelItem, prior_payload: dict | None) -> set[str]:
    """The fields the person has ruled on against this earlier version."""
    return {p for p, s in ((item.review or {}).get("settled_fields") or {}).items()
            if s.get("over") == value_at(prior_payload, p)}


def locks_of(item: TravelItem) -> set[str]:
    """Every field of this capture that holds a hand correction. A typed ruling
    is kept off `revision.field_locks` while it is what this capture changes
    (RULE-15 reads those as the values being overwritten), but it is a
    correction all the same."""
    typed = {p for p, s in ((item.review or {}).get("settled_fields") or {}).items()
             if s.get("by") == TYPED}
    return set((item.revision or {}).get("field_locks") or []) | typed


def prior_of(session: Session, item: TravelItem) -> TravelItem | None:
    prior_id = (item.revision or {}).get("prior_item_id")
    prior = session.get(TravelItem, prior_id) if prior_id else None
    # Only ever the same person's earlier capture (D-270).
    if prior is None or (settings.auth_required and prior.owner_id != item.owner_id):
        return None
    return prior


def earlier(session: Session, prior: TravelItem,
            item: TravelItem) -> tuple[dict, set[str]]:
    """(payload, corrected fields) of what `item` would change: the earlier
    capture, with what the person ruled on approved captures between the two."""
    payload, locks = payload_of(prior), locks_of(prior)
    between = (session.query(TravelItem)
               .filter(scope.same_owner_filter(prior), TravelItem.id != item.id,
                       TravelItem.canonical_key == prior.canonical_key,
                       TravelItem.created_at < item.created_at)
               .order_by(TravelItem.created_at, TravelItem.id).all()
               if prior.canonical_key else [])
    copied = False
    for one in between:
        rulings = (one.review or {}).get("settled_fields") or {}
        if (not rulings or (one.review or {}).get("action_taken") != "approved"
                or (one.revision or {}).get("prior_item_id") != prior.id):
            continue
        for pointer, ruling in rulings.items():
            if ruling.get("over") != value_at(payload, pointer):
                continue                          # lapsed: corrected again since
            if not copied:
                payload, copied = copy.deepcopy(payload), True
            _set(payload, pointer, value_at(payload_of(one), pointer))
            (locks.add if ruling.get("by") == TYPED else locks.discard)(pointer)
    return payload, locks


def open_fields(session: Session, item: TravelItem) -> list[dict]:
    """The fields still waiting for a pick: {path, label, mine, new, corrected}.
    Empty for a stale document (RULE-14): that is held for its age, and a pick
    wouldn't release it."""
    from app.review.routes import _fields, _is_logged
    revision = item.revision or {}
    clash = set(revision.get("field_locks") or []) & set(revision.get("changed_fields") or [])
    if (not clash or revision.get("stale") or _is_logged(item)
            or (item.review or {}).get("action_taken") in ("approved", "ignored")):
        return []
    prior = prior_of(session, item)
    if prior is None:
        return []
    was, corrected = earlier(session, prior, item)
    before = {f["path"]: f for f in _fields(was)}
    return [{"path": f["path"], "label": f["label"], "corrected": f["path"] in corrected,
             "mine": before[f["path"]]["value"], "new": f["value"]}
            for f in _fields(payload_of(item))
            if f["path"] in clash and f.get("editable") and f["path"] in before]
