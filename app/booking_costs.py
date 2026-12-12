"""A booking's price into its trip's Costs, when the booking is logged (D-263).

`log(...)` runs beside the `yonder.activity` commit target, after the
timeline item exists, and returns one result row (target "yonder.costs") for
the commit envelope. What it writes, per booking on a trip:

- one **Plan line** (a kept TripBudgetItem) for the full price, with its due
  date, linked to the timeline item;
- one **Actual** (a TripExpense) for what was paid at booking, linked to that
  Plan line (D-181) and to the timeline item, paid by the person who captured
  it (or whoever the reviewer picked) and split evenly between the travellers
  on the booking (D-175).

Both go through app/expenses.py, so shares, D-184 tags, `owner_id`, D-183
visibility and the trip's rate table (D-195) apply exactly as for a cost
entered by hand. Each row carries `source_key` (the booking, plus "#plan" or
"#paid") and `source_sig` (what was logged), so:

- a two-leg flight whose legs print one fare splits it equally, one Plan
  line (and Actual) per flight, each logged with its own timeline item
  (D-266); the same confirmation logged again finds its costs and adds none;
  a booking's other items never rewrite them, even when they print a
  different price;
- an amended confirmation (it updates the same timeline item) updates their
  amounts and due date (the title stays as first logged), unless someone changed them by hand
  (the row no longer matches its sig) or deleted them (an earlier commit on
  the trip logged that key and the row is gone) — those are left alone and the
  result says so.

Nothing here ever fails the timeline write: a cost that can't be logged is a
skipped row with the reason.
"""
from __future__ import annotations

import hashlib
import logging
from datetime import date
from decimal import ROUND_DOWN, Decimal, InvalidOperation

from sqlalchemy.orm import Session

from app import expenses
from app.models import TravelItem, Trip, TripBudgetItem, TripExpense, User

log = logging.getLogger("yonder.booking_costs")

TARGET = "yonder.costs"
SOURCE = "capture"
# A cost is revised only from the timeline item it was logged with: an amended
# confirmation updates that same item (keyed on its canonical key), while the
# booking's other legs, or another item sharing its reference, are different
# items and never rewrite it, whatever price they print.
SIBLING = "already logged with another part of this booking"
_CATEGORY = {"flight": "transport", "ground_transport": "transport",
             "lodging": "lodging", "event": "activities"}


# ---------------------------------------------------------------- reading the price

def _money(m) -> tuple[Decimal, str] | None:
    """A positive {amount, currency}, else None (a printed 0.00 is nothing paid)."""
    if not isinstance(m, dict) or not m.get("currency"):
        return None
    try:
        amount = Decimal(str(m.get("amount")))
    except (InvalidOperation, TypeError):
        return None
    return (amount, str(m["currency"]).upper()) if amount > 0 else None


def amounts(payload: dict) -> dict | None:
    """{"total": (amount, cur) | None, "paid": … | None, "due_date": str | None},
    or None when there's no price to log. The total is the printed total, else
    paid + due when they're in one currency.

    Only `payment` (schema 1.5.0) counts, never a bare `cost`: re-extracting
    real confirmations showed older `cost` values were often a bag fee or a
    figure the email doesn't print, so a capture from before 1.5.0 logs no
    costs unless someone enters its price on review (which writes `payment`)."""
    pay = payload.get("payment") or {}
    total = _money(pay.get("total"))
    paid, due = _money(pay.get("paid")), _money(pay.get("due"))
    if total is None and (paid or due):
        parts = [p for p in (paid, due) if p]
        if len({c for _, c in parts}) == 1:
            total = (sum(a for a, _ in parts), parts[0][1])
        else:
            total = paid or due
    if total is None and paid is None:
        return None
    return {"total": total, "paid": paid, "due_date": pay.get("due_date") or None}


def booking_key(item: TravelItem, payload: dict) -> str | None:
    """The booking, within its trip: its reference, else its booking group (one
    document's segments), else the item's own key. Legs of one booking share it,
    so its price is logged once."""
    ref = "".join(str(payload.get("booking_reference") or "").split()).upper()
    if ref:
        return f"ref:{ref}"[:190]
    if item.booking_group_id:
        return f"group:{item.booking_group_id}"[:190]
    if item.canonical_key:
        return f"item:{item.canonical_key}"[:190]
    return None


# ---------------------------------------------------------------- one fare, several flights

def _departs(payload: dict) -> str:
    f = payload.get("flight") or {}
    return str(((f.get("departure") or {}).get("time") or {}).get("local") or "")


def legs_of(session: Session, item: TravelItem, payload: dict) -> list[str]:
    """The canonical keys of the flights sharing this flight's fare, in flight
    order (D-266): the owner's flights on the same booking that print the same
    price, so the price isn't broken out per flight. Counted across captures,
    trips and review states, and once per flight (a capture sent twice, or an
    amended one, is the same flight), so the order things are logged in never
    changes the split. A single flight, or one with no booking to share, is
    just itself."""
    a = amounts(payload)
    key = booking_key(item, payload)
    if (payload.get("item_type") != "flight" or not a or not item.canonical_key
            or not key or key.startswith("item:")):
        return [item.canonical_key] if item.canonical_key else []
    q = session.query(TravelItem).filter(TravelItem.item_type == "flight",
                                         TravelItem.canonical_key.isnot(None))
    q = q.filter(TravelItem.owner_id == item.owner_id if item.owner_id
                 else TravelItem.owner_id.is_(None))
    if key.startswith("group:"):
        q = q.filter(TravelItem.booking_group_id == item.booking_group_id)
    fare = (a["total"], a["paid"])
    legs = {item.canonical_key: _departs(payload)}
    for other in q.all():
        p = item_payload(other)
        if other.canonical_key in legs or p.get("booking_status") == "cancelled":
            continue
        b = amounts(p)
        if b and booking_key(other, p) == key and (b["total"], b["paid"]) == fare:
            legs[other.canonical_key] = _departs(p)
    return sorted(legs, key=lambda k: (legs[k], k))


def _share(m, i: int, n: int):
    """Leg i's equal share of n; the first flight takes the rounding remainder,
    so the shares add up to the printed fare exactly."""
    if not m:
        return None
    amount, cur = m
    base = (amount / n).quantize(expenses.quantum(cur), rounding=ROUND_DOWN)
    return (amount - base * (n - 1) if i == 0 else base, cur)


def split_of(session: Session, item: TravelItem, payload: dict) -> tuple[int, int] | None:
    """(this flight's place, how many flights) when its fare is split, else None.
    A booking logged whole before D-266 stays whole: its other flights find
    those costs and add none."""
    legs = legs_of(session, item, payload)
    if len(legs) < 2 or _logged_whole(session, item.owner_id, booking_key(item, payload)):
        return None
    return legs.index(item.canonical_key), len(legs)


def _shared(a: dict | None, split: tuple[int, int] | None) -> dict | None:
    if not a or not split:
        return a
    i, n = split
    return {**a, "total": _share(a["total"], i, n), "paid": _share(a["paid"], i, n)}


def _leg_key(key: str, item: TravelItem) -> str:
    """One flight's own key within its booking, so each leg's share is logged
    (and amended) with its own timeline item."""
    h = hashlib.sha256(str(item.canonical_key).encode()).hexdigest()[:12]
    return f"{key[:177]}@{h}"


def title_of(payload: dict) -> str:
    t = payload.get("item_type")
    if t == "flight":
        f = payload.get("flight") or {}
        carrier = (f.get("marketing_carrier") or {})
        code = carrier.get("iata") or carrier.get("name") or ""
        dep = ((f.get("departure") or {}).get("place") or {}).get("iata")
        arr = ((f.get("arrival") or {}).get("place") or {}).get("iata")
        route = f" {dep}–{arr}" if dep and arr else ""
        return f"Flight {code} {f.get('flight_number') or ''}".strip() + route
    if t == "lodging":
        return (payload.get("lodging") or {}).get("property_name") or "Lodging"
    if t == "event":
        return (payload.get("event") or {}).get("title") or "Event"
    if t == "ground_transport":
        g = payload.get("ground_transport") or {}
        name = ((payload.get("provider") or {}).get("name")
                or str(g.get("mode") or "transport").replace("_", " ").capitalize())
        return " ".join(x for x in (name, g.get("service_number") or "") if x)
    return payload.get("title") or "Booking"


def sig(amount: str, currency: str, title: str) -> str:
    """A fingerprint of what was logged; a row that no longer matches it was
    changed by hand."""
    return hashlib.sha256(f"{amount}|{currency}|{title}".encode()).hexdigest()


def _fmt(a: Decimal, cur: str) -> str:
    return f"{cur} {expenses.money(a, cur):,}"


def describe(payload: dict, *, update: bool = False,
             split: tuple[int, int] | None = None) -> str | None:
    """One line for "what logging this will write". A split fare names the
    whole fare and how many flights share it (D-266)."""
    whole = amounts(payload)
    a = _shared(whole, split)
    if not a:
        return None
    parts = []
    if a["total"]:
        due = f", due {a['due_date']}" if a["due_date"] else ""
        of = (f" (its share of {_fmt(*whole['total'])} across {split[1]} flights)"
              if split else "")
        parts.append(f"a Plan line of {_fmt(*a['total'])}{of}{due}")
    if a["paid"]:
        parts.append(f"an Actual of {_fmt(*a['paid'])} paid")
    if update:
        return "Update its Costs to " + " and ".join(parts)
    return "Add " + " and ".join(parts) + " to the trip's Costs"


# ---------------------------------------------------------------- writing

def _logged_whole(session: Session, owner_id: str | None, key: str) -> bool:
    """Did this person log the booking as one price (before D-266, or before
    its other flights were captured)? On any of their trips: a flight on
    another trip mustn't add a share of a fare already counted whole."""
    return bool(owner_id) and any(
        session.query(model.id).filter(model.owner_id == owner_id,
                                       model.source_key.in_((key + "#plan", key + "#paid")))
        .first() for model in (TripBudgetItem, TripExpense))


def _logged_before(session: Session, trip_id: str, key: str) -> bool:
    """Did an earlier real commit on this trip log `key`? Then a missing row
    was deleted by hand, and stays deleted."""
    for it in session.query(TravelItem).filter(TravelItem.trip_id == trip_id).all():
        commit = it.commit or {}
        if commit.get("dry_run", True):
            continue
        for r in commit.get("results") or []:
            if r.get("target") == TARGET and any(
                    c.get("key") == key and c.get("id") for c in r.get("costs") or []):
                return True
    return False


def _spent_on(item: TravelItem) -> str:
    received = str((item.source or {}).get("received_at") or "")[:10]
    try:
        return date.fromisoformat(received).isoformat()
    except ValueError:
        return date.today().isoformat()


def log(session: Session, item: TravelItem, payload: dict, trip_id: str | None,
        activity_id: str | None, *, dry_run: bool) -> dict | None:
    """Log the booking's costs beside its timeline item. Returns the result row,
    or None when the booking has no price (nothing to say)."""
    a = amounts(payload)
    if not a or not trip_id:
        return None
    key = booking_key(item, payload)
    # One fare printed on every flight of a booking is split between them
    # (D-266), each flight's share under its own key.
    split = split_of(session, item, payload) if key else None
    if split:
        a, key = _shared(a, split), _leg_key(key, item)
    row = {"target": TARGET, "operation": "create", "ok": True, "dry_run": dry_run,
           "text": describe(payload, split=split)}
    review = item.review or {}
    if review.get("costs_off"):
        return {**row, "operation": "skip", "skipped": "costs switched off on review"}
    trip = session.get(Trip, trip_id)
    if key is None or trip is None:
        return {**row, "operation": "skip", "skipped": "no booking to key the costs on"}

    from app.trips import who
    roster = who.roster_ids(session, trip_id)
    owner = session.get(User, item.owner_id) if item.owner_id else None
    payer = review.get("cost_payer_id")
    if payer not in roster:
        payer = getattr(owner, "traveler_id", None)
    if not roster:
        return {**row, "operation": "skip",
                "skipped": "this trip has no travellers yet, so its costs weren't logged"}
    if owner is None or payer not in roster:
        return {**row, "operation": "skip",
                "skipped": "the person who captured it isn't a traveller on this trip, "
                           "so its costs weren't logged"}
    tagged = (who.activity_map(session, [activity_id]).get(activity_id) or []
              if activity_id else [])
    people = [t for t in tagged if t in roster] or list(roster)
    if dry_run:
        return _preview(session, item, trip, key, a, row, split)
    if _hand_entered(session, trip_id, activity_id):
        return {**row, "operation": "skip", "skipped": HAND_ENTERED}

    title = title_of(payload)
    category = _CATEGORY.get(payload.get("item_type"), "other")
    done: list[dict] = []
    plan = None
    try:
        if a["total"]:
            plan, state = _upsert_plan(session, owner, trip, key + "#plan", title, category,
                                       a["total"], a["due_date"], people, activity_id)
            done.append({"slot": "plan", "key": key + "#plan",
                         "id": plan.id if plan else None, "state": state})
        if a["paid"]:
            e, state = _upsert_paid(session, owner, trip, key + "#paid", title, category,
                                    a["paid"], payer, people, activity_id,
                                    plan.id if plan else None, _spent_on(item))
            done.append({"slot": "paid", "key": key + "#paid",
                         "id": e.id if e else None, "state": state})
    except ValueError as ex:
        # A cost the rules refuse (e.g. an amount out of range) never blocks the
        # timeline write. The message is about the cost, never a credential.
        # A Plan line created just now goes again, so a booking never keeps
        # half its costs (the expenses service flushes, it doesn't commit).
        if plan is not None and done and done[0]["state"] == "created":
            expenses.delete_budget(session, plan)
            session.flush()
        log.info("booking costs for %s not logged: %s", item.id, ex)
        return {**row, "operation": "skip", "skipped": f"costs not logged: {ex}"}
    states = {c["state"] for c in done}
    row["operation"] = ("create" if "created" in states else
                        "update" if "updated" in states else "skip")
    if row["operation"] == "skip":
        row["skipped"] = "; ".join(sorted(states))
    return {**row, "costs": done}


_NO_DUE = object()          # an Actual has no due date to compare


def _would(row, logged_before: bool, activity_id, amount: Decimal, cur: str,
           due_date=_NO_DUE) -> str:
    """What logging would do to one slot: "created", "updated" or why not."""
    if row is None:
        return "deleted by hand, not added again" if logged_before else "created"
    if row.activity_id != activity_id:
        return SIBLING
    if row.source_sig != sig(row.amount, row.currency, row.title):
        return "changed by hand, left as it is"
    same = (row.amount, row.currency) == (expenses._fmt(expenses.money(amount, cur)), cur)
    if same and (due_date is _NO_DUE or row.due_on == due_date):
        return "already logged"
    return "updated"


def item_payload(item: TravelItem) -> dict:
    return (item.extraction or {}).get("payload") or {}


# Costs someone typed for this booking before it was logged (every cost from
# before D-263 has no source_key) already count it: logging the booking again,
# say from an amended confirmation, must not add it a second time.
HAND_ENTERED = "already in Costs, entered by hand"


def _hand_entered(session: Session, trip_id: str, activity_id: str | None) -> bool:
    """Is a hand-entered cost (no source_key) linked to this timeline item?"""
    if not activity_id:
        return False
    return any(session.query(model.id).filter(model.trip_id == trip_id,
                                               model.activity_id == activity_id,
                                               model.source_key.is_(None)).first()
               for model in (TripBudgetItem, TripExpense))


def _preview(session: Session, item: TravelItem, trip: Trip, key: str, a: dict,
             row: dict, split: tuple[int, int] | None = None) -> dict:
    """The dry run's row: what the real run will do, read without writing. The
    timeline item an update would revise is the one already keyed on this
    item's canonical key."""
    from app.models import TripActivity
    act = (session.query(TripActivity)
           .filter(TripActivity.trip_id == trip.id,
                   TripActivity.source_item_key == item.canonical_key).first()
           if item.canonical_key else None)
    act_id = act.id if act else None
    if _hand_entered(session, trip.id, act_id):
        return {**row, "operation": "skip", "skipped": HAND_ENTERED}
    states = []
    for slot, model, money_, due in (("plan", TripBudgetItem, a["total"], a["due_date"]),
                                     ("paid", TripExpense, a["paid"], _NO_DUE)):
        if not money_:
            continue
        k = f"{key}#{slot}"
        existing = (session.query(model)
                    .filter(model.trip_id == trip.id, model.source_key == k).first())
        before = existing is None and _logged_before(session, trip.id, k)
        states.append(_would(existing, before, act_id, *money_, due_date=due))
    if "created" in states:
        return row
    if "updated" in states:
        return {**row, "operation": "update",
                "text": describe(item_payload(item), update=True, split=split)}
    return {**row, "operation": "skip", "skipped": "; ".join(sorted(set(states)))}


def _upsert_plan(session, owner, trip, key, title, category, total, due_date, people,
                 activity_id):
    amount, cur = total
    b = (session.query(TripBudgetItem)
         .filter(TripBudgetItem.trip_id == trip.id, TripBudgetItem.source_key == key).first())
    state = _would(b, b is None and _logged_before(session, trip.id, key), activity_id,
                   amount, cur, due_date)
    if state == "created":
        b = expenses.create_budget(session, owner, trip, expenses.BudgetInput(
            amount=amount, currency=cur, title=title, category=category,
            traveler_ids=people, activity_id=activity_id, source=SOURCE))
        b.due_on, b.source_key = due_date, key
        b.source_sig = sig(b.amount, b.currency, b.title)
        return b, state
    if state != "updated":
        return b, state
    # The title stays as first logged: a booking's other legs name themselves
    # differently, and that isn't a change to its price.
    expenses.update_budget(session, owner, trip, b, {"amount": amount, "currency": cur})
    b.due_on = due_date
    b.source_sig = sig(b.amount, b.currency, b.title)
    return b, "updated"


def _upsert_paid(session, owner, trip, key, title, category, paid, payer, people,
                 activity_id, plan_id, spent_on):
    amount, cur = paid
    e = (session.query(TripExpense)
         .filter(TripExpense.trip_id == trip.id, TripExpense.source_key == key).first())
    state = _would(e, e is None and _logged_before(session, trip.id, key), activity_id,
                   amount, cur)
    if state == "created":
        e = expenses.create(session, owner, trip, expenses.ExpenseInput(
            amount=amount, currency=cur, payer_id=payer, title=title, spent_on=spent_on,
            traveler_ids=people, category=category, activity_id=activity_id,
            budget_item_id=plan_id, source=SOURCE))
        e.source_key = key
        e.source_sig = sig(e.amount, e.currency, e.title)
        return e, state
    if state != "updated":
        return e, state
    expenses.update(session, owner, trip, e, {"amount": amount, "currency": cur})
    e.source_sig = sig(e.amount, e.currency, e.title)
    return e, "updated"
