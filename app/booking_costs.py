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

- a two-leg flight, or the same confirmation logged again, finds its costs
  and adds none;
- an amended confirmation updates their amounts and due date (the title
  stays as first logged), unless someone changed them by hand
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
from decimal import Decimal, InvalidOperation

from sqlalchemy.orm import Session

from app import expenses
from app.models import TravelItem, Trip, TripBudgetItem, TripExpense, User

log = logging.getLogger("yonder.booking_costs")

TARGET = "yonder.costs"
SOURCE = "capture"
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
    `cost`, else paid + due when they're in one currency."""
    pay = payload.get("payment") or {}
    total = _money(pay.get("total")) or _money(payload.get("cost"))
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


def describe(payload: dict) -> str | None:
    """One line for the review's "what logging this will write"."""
    a = amounts(payload)
    if not a:
        return None
    parts = []
    if a["total"]:
        due = f", due {a['due_date']}" if a["due_date"] else ""
        parts.append(f"a Plan line of {_fmt(*a['total'])}{due}")
    if a["paid"]:
        parts.append(f"an Actual of {_fmt(*a['paid'])} paid")
    return "Add " + " and ".join(parts) + " to the trip's Costs"


# ---------------------------------------------------------------- writing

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
    row = {"target": TARGET, "operation": "create", "ok": True, "dry_run": dry_run,
           "text": describe(payload)}
    review = item.review or {}
    if review.get("costs_off"):
        return {**row, "operation": "skip", "skipped": "costs switched off on review"}
    key = booking_key(item, payload)
    trip = session.get(Trip, trip_id)
    if key is None or trip is None:
        return {**row, "operation": "skip", "skipped": "no booking to key the costs on"}

    from app.trips import who
    roster = who.roster_ids(session, trip_id)
    owner = session.get(User, item.owner_id) if item.owner_id else None
    payer = review.get("cost_payer_id")
    if payer not in roster:
        payer = getattr(owner, "traveler_id", None)
    if owner is None or payer not in roster:
        return {**row, "operation": "skip",
                "skipped": "the person who captured it isn't a traveller on this trip, "
                           "so its costs weren't logged"}
    tagged = (who.activity_map(session, [activity_id]).get(activity_id) or []
              if activity_id else [])
    people = [t for t in tagged if t in roster] or list(roster)
    if dry_run:
        return row

    title = title_of(payload)
    category = _CATEGORY.get(payload.get("item_type"), "other")
    done: list[dict] = []
    try:
        plan = None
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
        log.info("booking costs for %s not logged: %s", item.id, ex)
        return {**row, "operation": "skip", "skipped": f"costs not logged: {ex}",
                "costs": done}
    states = {c["state"] for c in done}
    row["operation"] = ("create" if "created" in states else
                        "update" if "updated" in states else "skip")
    if row["operation"] == "skip":
        row["skipped"] = "; ".join(sorted(states))
    return {**row, "costs": done}


def _upsert_plan(session, owner, trip, key, title, category, total, due_date, people,
                 activity_id):
    amount, cur = total
    b = (session.query(TripBudgetItem)
         .filter(TripBudgetItem.trip_id == trip.id, TripBudgetItem.source_key == key).first())
    if b is None:
        if _logged_before(session, trip.id, key):
            return None, "deleted by hand, not added again"
        b = expenses.create_budget(session, owner, trip, expenses.BudgetInput(
            amount=amount, currency=cur, title=title, category=category,
            traveler_ids=people, activity_id=activity_id, source=SOURCE))
        b.due_on, b.source_key = due_date, key
        b.source_sig = sig(b.amount, b.currency, b.title)
        return b, "created"
    if b.source_sig != sig(b.amount, b.currency, b.title):
        return b, "changed by hand, left as it is"
    new_amount = expenses._fmt(expenses.money(amount, cur))
    if (b.amount, b.currency, b.due_on) == (new_amount, cur, due_date):
        return b, "already logged"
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
    if e is None:
        if _logged_before(session, trip.id, key):
            return None, "deleted by hand, not added again"
        e = expenses.create(session, owner, trip, expenses.ExpenseInput(
            amount=amount, currency=cur, payer_id=payer, title=title, spent_on=spent_on,
            traveler_ids=people, category=category, activity_id=activity_id,
            budget_item_id=plan_id, source=SOURCE))
        e.source_key = key
        e.source_sig = sig(e.amount, e.currency, e.title)
        return e, "created"
    if e.source_sig != sig(e.amount, e.currency, e.title):
        return e, "changed by hand, left as it is"
    new_amount = expenses._fmt(expenses.money(amount, cur))
    if (e.amount, e.currency) == (new_amount, cur):
        return e, "already logged"
    expenses.update(session, owner, trip, e, {"amount": amount, "currency": cur})
    e.source_sig = sig(e.amount, e.currency, e.title)
    return e, "updated"
