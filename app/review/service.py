"""Review actions shared by the web queue (app/review/routes.py) and the JSON
API (app/api_v1.py, YONDER-57), so the two surfaces can never disagree on what
an edit, an approval or an ignore does.

Every function takes an item the caller has ALREADY scoped (scope.require_capture
/ capture_or_none) and commits its own changes. Approving only STAGES an item;
nothing here writes to AirTrail or AdventureLog (D-31).
"""
from __future__ import annotations

import copy
import re
from datetime import datetime, timezone

from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.models import TravelItem


class ReviewError(ValueError):
    """A request the item can't take (bad field path, unparseable value…)."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _mark(item: TravelItem, *attrs: str) -> None:
    # JSON columns are not mutation-tracked; be explicit.
    for a in attrs:
        flag_modified(item, a)


def apply_edits(session: Session, item: TravelItem, *, fields: dict[str, str] | None = None,
                passenger_ids: list[str] | None = None,
                traveler_ids: list[int] | None = None,
                costs_off: bool | None = None, cost_payer_id: int | None = None,
                picks: dict[str, str] | None = None,
                strict: bool = False, resolved_by: str = "review-ui") -> list[str]:
    """Apply a reviewer's corrections, then re-resolve. Returns the changed
    payload pointers.

    - `fields`: {json pointer: typed value} for the item's EDITABLE fields
      (routes._fields). Every changed pointer becomes a FIELD LOCK
      (D-13/RULE-15), so a later capture can't silently overwrite it.
    - `passenger_ids`: flights — the chosen Traveller identity ids (never free
      text); [] clears the list. None = unchanged.
    - `traveler_ids`: non-flights — "who is this for", kept on the review.
      None = unchanged.
    - `costs_off` / `cost_payer_id`: D-263 — log no costs for this booking;
      who paid (a traveller on the item's trip). Kept on the review, like
      traveler_ids. None = unchanged.
    - `picks`: D-302 — {json pointer: "mine" | "new"} for the fields where this
      capture disagrees with an earlier correction. A different value typed into
      the same field wins over its pick.
    `strict` (the API) rejects unknown/non-editable paths, unparseable dates and
    unknown ids with ReviewError; the web form silently skips them as before.
    """
    from app.review.routes import _apply_edit, _fields, _normalize_local, _reresolve
    extraction = dict(item.extraction or {})
    # DEEP copy: a shallow one shares nested dicts with item.extraction, so the
    # edit would mutate the loaded value in place and SQLAlchemy would skip the
    # UPDATE (see routes.save history).
    payload = copy.deepcopy(extraction.get("payload") or {})
    specs = {f["path"]: f for f in _fields(payload) if f.get("editable")}

    from app.review import conflicts
    disagreeing = {f["path"]: f for f in conflicts.open_fields(session, item)} if picks else {}

    changed: list[str] = []
    for path, value in (fields or {}).items():
        spec = specs.get(path)
        if spec is None:
            if strict:
                raise ReviewError(f"not an editable field on this item: {path}")
            continue
        raw = "" if value is None else str(value)
        if strict and spec["kind"] == "datetime" and raw.strip() \
                and _normalize_local(raw) is None:
            raise ReviewError(f"can't read {raw!r} as a date/time for {path} "
                              "(use YYYY-MM-DD or YYYY-MM-DDTHH:MM)")
        if strict and spec["kind"] == "select" and raw and raw not in spec.get("options", []):
            raise ReviewError(f"{path} must be one of {spec.get('options')}")
        if strict and raw.strip() and spec["kind"] in _TYPED:
            from app.review.routes import parse_amount
            ok = {"number": lambda v: parse_amount(v) is not None,
                  "currency": lambda v: re.fullmatch(r"[A-Za-z]{3}", v),
                  "date": lambda v: re.fullmatch(r"\d{4}-\d{2}-\d{2}", v)}[spec["kind"]]
            if not ok(raw.strip()):
                raise ReviewError(f"can't read {raw!r} for {path}: {_TYPED[spec['kind']]}")
        if _apply_edit(payload, path, raw, spec["kind"]):
            changed.append(path)

    taken: list[str] = []                    # fields where this capture's value stands
    for path, pick in (picks or {}).items():
        if path not in disagreeing or path in changed:
            continue
        if pick == conflicts.NEW:
            taken.append(path)
        elif pick == conflicts.MINE and _apply_edit(payload, path, disagreeing[path]["mine"],
                                                    specs[path]["kind"]):
            changed.append(path)

    if any(p.startswith("/payment/") for p in changed):
        problem = tidy_payment(payload)
        if problem and strict:
            raise ReviewError(problem)

    if passenger_ids is not None:
        from app.resolving import load_identities
        # Only the capture owner's people (D-265): an id for anyone else is
        # unknown, as if it didn't exist.
        idents = {i.id: i for i in load_identities(session, item.owner_id, scoped=True,
                                                   household=True)}
        wanted = [str(i) for i in passenger_ids]
        unknown = [i for i in wanted if i not in idents]
        if strict and payload.get("item_type") != "flight":
            raise ReviewError("passengers apply to flights only; use traveler_ids")
        if strict and unknown:
            raise ReviewError(f"unknown traveller ids: {unknown}")
        chosen = [idents[i] for i in wanted if i in idents]
        new_travelers = [{"raw_name": i.display_name} for i in chosen]
        if new_travelers != (payload.get("travelers") or []):
            payload["travelers"] = new_travelers
            changed.append("/travelers")
        # A household member's name is matched only on a booking where someone
        # ticked them (SPEC-16 §4), so the tick itself is kept.
        by_name = {i.id for i in load_identities(session, item.owner_id, scoped=True)}
        ticked = [i.id for i in chosen if i.id not in by_name]
        review = dict(item.review or {})
        if ticked != (review.get("picked_passengers") or []):
            review["picked_passengers"] = ticked
            item.review = review
            if "/travelers" not in changed:
                changed.append("/travelers")

    if traveler_ids is not None:
        picked = sorted({int(t) for t in traveler_ids})
        if strict:
            from app.trips import who
            if payload.get("item_type") == "flight":
                raise ReviewError("a flight's travellers are its passengers; use passengers")
            if not item.trip_id:
                raise ReviewError("file the item to a trip first (traveler_ids are that "
                                  "trip's travellers)")
            off = set(picked) - set(who.roster_ids(session, item.trip_id))
            if off:
                raise ReviewError(f"not travellers on this item's trip: {sorted(off)}")
        review = dict(item.review or {})
        if review.get("traveler_ids") != picked:
            review["traveler_ids"] = picked
            item.review = review
            _mark(item, "review")
            session.commit()

    if costs_off is not None or cost_payer_id is not None:
        review = dict(item.review or {})
        before = (review.get("costs_off"), review.get("cost_payer_id"))
        if costs_off is not None:
            review["costs_off"] = bool(costs_off)
        if cost_payer_id is not None:
            from app.trips import who
            if not item.trip_id or cost_payer_id not in who.roster_ids(session, item.trip_id):
                if strict:
                    raise ReviewError("cost_payer_id must be a traveller on this item's trip"
                                      if item.trip_id else
                                      "file the item to a trip first (the payer is one of "
                                      "that trip's travellers)")
            else:
                review["cost_payer_id"] = int(cost_payer_id)
        if (review.get("costs_off"), review.get("cost_payer_id")) != before:
            item.review = review
            _mark(item, "review")
            session.commit()

    if changed and extraction.get("extractor") in _DIRECTIONS:
        _own_route_dates(item, payload, changed)

    if changed or taken:
        extraction["payload"] = payload
        item.extraction = extraction
        revision = dict(item.revision or {})
        revision["field_locks"] = sorted(set(revision.get("field_locks") or []) | set(changed))
        item.revision = revision
        review = dict(item.review or {})
        # D-302: changing a field on a newer capture is a ruling on the earlier
        # value, or their own edit would be held against them (RULE-15).
        prior = conflicts.prior_of(session, item)
        if prior is not None:
            before, _ = conflicts.earlier(session, prior, item)
            rulings = dict(review.get("settled_fields") or {})
            for p in (*changed, *taken):
                over = conflicts.value_at(before, p)
                rulings.pop(p, None)
                if conflicts.value_at(payload, p) != over:
                    rulings[p] = {"by": conflicts.NEW if p in taken else conflicts.TYPED,
                                  "over": over}
            review["settled_fields"] = rulings
        review.update({"action_taken": "edited", "resolved_at": _now(),
                       "resolved_by": resolved_by})
        item.review = review
        status = dict(item.status or {})
        status["resolve"] = "pending"        # re-run resolution on the corrected payload
        item.status = status
        _mark(item, "extraction", "revision", "review", "status")
        session.commit()
        _reresolve(session, item)
    return changed


_TYPED = {"number": "use a plain amount, e.g. 1200.50",
          "currency": "use a 3-letter currency code, e.g. EUR",
          "date": "use YYYY-MM-DD"}


def tidy_payment(payload: dict) -> str | None:
    """Put a reviewer-edited price back into schema shape (D-263): every amount
    is a whole {amount, currency}; a blank amount drops its slot; an amount
    entered without a currency takes the booking's other currency. `cost` stays
    the total, as the schema says. Returns why it couldn't (an amount with no
    currency anywhere), having dropped that amount."""
    pay = payload.get("payment")
    if not isinstance(pay, dict):
        return None
    slots = ("total", "paid", "due")
    known = [m.get("currency") for s in slots
             if isinstance(m := pay.get(s), dict) and m.get("currency")]
    fallback = known[0] if known else (payload.get("cost") or {}).get("currency")
    problem = None
    for s in slots:
        m = pay.get(s)
        if not isinstance(m, dict) or m.get("amount") is None:
            pay[s] = None
            continue
        cur = m.get("currency") or fallback
        if not cur:
            problem = f"give a currency for the {s} amount"
            pay[s] = None
            continue
        pay[s] = {"amount": m["amount"], "currency": cur}
    pay.setdefault("due_date", None)
    if not any(pay.get(s) for s in slots) and not pay.get("due_date"):
        payload["payment"] = None
        payload["cost"] = None
        return problem
    payload["payment"] = {s: pay.get(s) for s in (*slots, "due_date")}
    payload["cost"] = pay.get("total")
    return problem


_DIRECTIONS = {"maps_url", "apple_maps_url"}            # rules.DIRECTIONS_EXTRACTORS
_ROUTE_TIMES = {"/ground_transport/departure/time": "depart",
                "/ground_transport/arrival/time": "arrive"}


def _own_route_dates(item: TravelItem, payload: dict, changed: list[str]) -> None:
    """A date the person adds to a directions route (often one captured with no
    date yet, D-210) is THEIR date, which is exactly what RULE-34 asks of a
    route: stamp it origin=capture_context and record it on the capture, as if
    they had typed it when they captured the link."""
    edited = [p for p in changed if p in _ROUTE_TIMES]
    if not edited:
        return
    source = dict(item.source or {})
    cc = dict(source.get("capture_context") or {})
    g = payload.get("ground_transport") or {}
    for path in edited:
        dt = ((g.get("departure" if _ROUTE_TIMES[path] == "depart" else "arrival")
               or {}).get("time")) or {}
        local = str(dt.get("local") or "")
        if not local:
            continue
        dt["origin"] = "capture_context"
        if _ROUTE_TIMES[path] == "depart":
            cc["travel_date"] = local[:10]
            cc["travel_time"] = local[11:16] if "T" in local else None
        elif local[:10] != (cc.get("travel_date") or local[:10]):
            cc["end_date"] = local[:10]
    # A same-day route arrives on its departure day (as the extractor builds
    # one): an arrival with no date yet takes that day, date only (D-06).
    arr = (g.get("arrival") or {})
    if cc.get("travel_date") and (arr.get("time") or {}).get("precision") == "none":
        arr["time"] = {"local": cc.get("end_date") or cc["travel_date"],
                       "precision": "date", "origin": "capture_context"}
    source["capture_context"] = cc
    item.source = source
    _mark(item, "source")


def approve(session: Session, item: TravelItem, *, resolved_by: str = "review-ui") -> bool:
    """Stage the item for logging. Only a RESOLVED item (resolve == ok) stages;
    an item that isn't resolved is re-resolved first, so an approval always
    judges the item as it stands NOW — e.g. a hotel deferred before its trip
    existed, then linked to it (YONDER-222). Returns whether it was approved
    (False = still needs attention; see its reasons)."""
    from app import linked_filing
    from app.review.routes import _reresolve
    if (item.status or {}).get("resolve") != "ok":
        _reresolve(session, item)
        session.refresh(item)
    if linked_filing.waits(session, item):     # D-297: the person sends it, nobody else
        return False
    if (item.status or {}).get("resolve") != "ok":
        return False
    review = dict(item.review or {})
    review.update({"required": False, "action_taken": "approved",
                   "resolved_at": _now(), "resolved_by": resolved_by})
    item.review = review
    status = dict(item.status or {})
    status["resolve"] = "ok"
    item.status = status
    _mark(item, "review", "status")
    session.commit()
    return True


def unapprove(session: Session, item: TravelItem) -> bool:
    """Take back an approval that hasn't been logged yet, and re-resolve so the
    item returns to its natural bucket. A LOGGED item can't be un-approved (the
    write already happened). Returns whether it was un-approved."""
    from app.review.routes import _is_logged, _reresolve
    if _is_logged(item):
        return False
    review = dict(item.review or {})
    for k in ("action_taken", "resolved_at", "resolved_by"):
        review.pop(k, None)
    item.review = review
    _mark(item, "review")
    session.commit()
    _reresolve(session, item)
    return True


def ignore(session: Session, item: TravelItem, *, resolved_by: str = "review-ui") -> None:
    """Take the item off the pipeline (terminal): it writes nothing."""
    review = dict(item.review or {})
    review.update({"required": False, "action_taken": "ignored",
                   "resolved_at": _now(), "resolved_by": resolved_by})
    resolution = dict(item.resolution or {})
    resolution["outcome"] = "ignored"
    resolution["targets"] = []
    status = dict(item.status or {})
    status["resolve"] = "skipped"
    item.review, item.resolution, item.status = review, resolution, status
    _mark(item, "review", "resolution", "status")
    session.commit()


# Review reasons that only say "which trip?" — a capture held for nothing else is
# one a new or re-dated trip can settle.
_TRIP_ONLY_REASONS = {"no_collection_match", "ambiguous_collection"}


def recheck_for_trip(session: Session, trip, user) -> int:
    """Re-check the captures waiting for a trip that `trip` now covers, right
    after it is created or its dates change (YONDER-222). Before this, a hotel
    captured ahead of its trip sat in "Waiting for a trip" until its TTL sweep
    even though the trip now existed.

    Only `user`'s own captures (scope.capture_filter) that are unlinked and
    unpinned, not yet approved / ignored / logged, held only for want of a trip,
    and whose dates fall inside the trip's. Re-resolving is deterministic and
    safe to repeat; the resolver still links only when EXACTLY one of the
    capture owner's own trips contains it, so a new overlapping trip never
    guesses. Returns how many were re-checked."""
    from app import scope
    from app.review.routes import _is_logged, _reresolve
    from resolve.targets import item_date_span
    start, end = (trip.start_date or "")[:10], (trip.end_date or "")[:10]
    if not (start and end):
        return 0
    rows = (session.query(TravelItem)
            .filter(scope.capture_edit_filter(user), TravelItem.trip_id.is_(None))
            .all())
    n = 0
    for item in rows:
        review = item.review or {}
        if review.get("trip_pinned") or review.get("action_taken") in ("approved", "ignored"):
            continue
        reasons = set(review.get("reasons") or [])
        waiting = (item.status or {}).get("resolve") == "deferred"
        if not (waiting or (reasons and reasons <= _TRIP_ONLY_REASONS)) or _is_logged(item):
            continue
        s, e = item_date_span((item.extraction or {}).get("payload") or {})
        if not (s and e and start <= s and e <= end):
            continue
        _reresolve(session, item)
        n += 1
    return n
