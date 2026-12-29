"""Run·dere — the costs a traveller on another server is part of (SPEC-14 §4, D-298): the
host's side. app/link_payload.py puts them in the document.

What they get is what a traveller here sees of the actual costs (D-183), by the same
functions, and less of each cost: no notes, comments, place, plan or files, and not who
entered it. The numbers are this server's, worked out before anything is left off the
list. Someone who was on a cost and has left the trip is said as nobody.

**A cost never keeps the trip from going.** The list takes the room the trip leaves, and
one that can't be written as the schema has it is counted instead of sent. A stored number
nobody can add up leaves out the whole block, because then there are no balances either.
"""
from __future__ import annotations

import json
import logging
import re
from decimal import Decimal
from types import SimpleNamespace

from sqlalchemy.orm import Session

from app import expenses as costs
from app.trip_outgoing import day, year_ok

log = logging.getLogger("rundere.links")

MAX_LISTED = 1000
MAX_SHARES = 5000                        # people named on them, all together
MAX_ON_ONE = 200                         # of them on one cost
MAX_LINES = 400                          # balances, and suggested payments
MAX_BYTES = 1024 * 1024
_NUMBER = re.compile(r"(0|[1-9][0-9]{0,21})(\.[0-9]{1,10})?")
_CURRENCY = re.compile(r"[A-Z]{3}")


def _money(value: Decimal | None) -> str:
    return costs._fmt(value) if value else "0"


def size(block: dict) -> int:
    return len(json.dumps(block, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _one(e, shares, currency: str | None, refs: dict[int, str]) -> dict | None:
    """A cost as it is sent, or None when it doesn't fit the schema."""
    if (e.kind not in (costs.EXPENSE, costs.SETTLEMENT) or e.split not in (costs.EQUAL, costs.EXACT)
            or len(shares) > MAX_ON_ONE or not e.currency):
        return None
    converted, on = costs.converted(e, currency), day(e.spent_on)
    numbers = [e.amount, *(s.amount for s in shares),
               *([e.rate, converted] if e.rate is not None else [])]
    if not all(_NUMBER.fullmatch(n or "") for n in numbers) or not _CURRENCY.fullmatch(e.currency):
        return None
    return {"ref": e.id, "kind": e.kind, "title": (e.title or "")[:200],
            "date": on if year_ok(on) else None,
            "category": e.category if e.category in costs.CATEGORIES else "other",
            "split": e.split, "amount": e.amount, "currency": e.currency, "rate": e.rate,
            "converted": converted, "paid_by": refs.get(e.payer_id),
            "shares": [{"person": refs.get(s.traveler_id), "amount": s.amount} for s in shares]}


def block(session: Session, link, trip, refs: dict[int, str], room: int) -> dict | None:
    try:
        return _block(session, link, trip, refs, room)
    except (ArithmeticError, TypeError, ValueError) as ex:
        # Not the error itself: it can hold the amount.
        log.error("a trip's costs could not be written for another server (%s)",
                  type(ex).__name__)
        return None


def _block(session: Session, link, trip, refs: dict[int, str], room: int) -> dict | None:
    """The `costs` of the document, in `room` bytes at most, or None when not even the
    balances fit. `refs`: what this link calls the people on the trip."""
    # As that person, and nobody's account: what they entered for others isn't theirs here.
    them = SimpleNamespace(id=None, traveler_id=link.traveler_id)
    rows, shares = costs.visible_expenses(session, trip, them)
    said = costs.summarize(session, trip, them, (rows, shares))
    # Without a cost of theirs, not the currency either: the first cost anyone enters sets
    # it, so it would tell them that there is one.
    out = {"currency": said.currency if rows else None, "total": _money(said.total),
           "unlisted": 0, "list": [],
           "balances": [{"person": refs.get(t), "paid": _money(said.paid.get(t)),
                         "share": _money(said.share.get(t)), "net": _money(net)}
                        for t, net in sorted(said.net.items())],
           "transfers": [{"from": refs.get(a), "to": refs.get(b), "amount": _money(amount)}
                         for a, b, amount in said.transfers]}
    numbers = [out["total"], *(n for b in out["balances"] for n in (b["paid"], b["share"])),
               *(b["net"].removeprefix("-") for b in out["balances"]),
               *(t["amount"] for t in out["transfers"])]
    if not all(map(_NUMBER.fullmatch, numbers)):
        raise ValueError                         # "NaN" adds up without an error
    room = min(room, MAX_BYTES) - size(out) - 100
    if said.currency and not _CURRENCY.fullmatch(said.currency):
        return None
    if room < 0 or max(len(out["balances"]), len(out["transfers"])) > MAX_LINES:
        return None
    named = 0
    for e in rows[:MAX_LISTED]:                  # newest first
        one = _one(e, shares.get(e.id, []), said.currency, refs)
        if one is None:
            continue
        room, named = room - size(one) - 1, named + len(one["shares"])
        if room < 0 or named > MAX_SHARES:
            break
        out["list"].append(one)
    out["unlisted"] = len(rows) - len(out["list"])
    return out
