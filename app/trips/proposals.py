"""Run·dere 5.1 — firm and proposed times on the timeline (SPEC-8 §16, D-252).

Each timeline item keeps its FIRM time where it always has (`values["when"]` /
`values["endWhen"]`, with `starts_at` as the denormalised copy) and may carry a
PROPOSED time in its own columns (`proposed_start`, `proposed_end`,
`proposed_by`, `proposed_at`). The status is derived from which are set and is
never stored, so it can't drift from the times (§16.1).

Two different questions are answered here, and every reader asks one of them:

- **Does it count?** (`counts`, `counting`) Planning — the budget, packing, the
  PDF, the dashboard, Discover's trip context, the trip theme and the external
  pushes — uses only items with a firm date. A pure proposal counts for nothing.
- **Is it a pure proposal?** (`is_pure_proposal`) Who may SEE one is a scope
  question: `scope.visible_activities` hides pure proposals from viewers and
  calls this predicate, so the two can't disagree.

This module imports no models at the top, so `app.models` can register the
insert hook below without a cycle.
"""
from __future__ import annotations

from datetime import datetime, timezone

NOTE = "note"
LODGING = "lodging"

# §16.1: a date-only hotel gets a tentative 3 PM check-in and 11 AM check-out —
# proposed only, never written to values["when"], so D-06 holds and no time is
# invented as firm.
HOTEL_CHECK_IN = "15:00"
HOTEL_CHECK_OUT = "11:00"

# §16.3: the drop time on an empty day when the person hasn't set their own.
DEFAULT_DAY_START = "08:00"


def _date_only(value: str | None) -> bool:
    return bool(value) and len(value) == 10


def has_firm_date(a) -> bool:
    """A firm date is a non-empty `starts_at` (D-210 kept undated items as "")."""
    return bool(a.starts_at)


def is_pure_proposal(a) -> bool:
    """No firm date, and not a Note: a timeline Note is always firm, dated or
    not (owner, 2026-11-26)."""
    return a.type != NOTE and not has_firm_date(a)


def counts(a) -> bool:
    """Whether planning uses this item: anything but a pure proposal (§16.1). A
    date-only hotel counts on its nights; a firm item with a pending proposal
    counts at its firm time until it's locked; an undated Note stays firm, as
    it always was (planning that needs a date skips it anyway)."""
    return not is_pure_proposal(a)


def counting(acts) -> list:
    return [a for a in acts if counts(a)]


def plan_status(a) -> str:
    """`firm` or `proposed`, as the API reports it (§16.5)."""
    return "proposed" if is_pure_proposal(a) else "firm"


def has_proposal(a) -> bool:
    return bool(getattr(a, "proposed_start", None))


def seed_hotel_times(a) -> bool:
    """Give a date-only lodging item its tentative check-in and check-out as a
    proposal. Called once, when the item is created (the insert hook in
    app/models.py) or when migration 0060 first runs — never on a later save,
    so someone who clears them doesn't see them come back (§16.1). Returns
    whether it set anything."""
    if a.type != LODGING or has_proposal(a):
        return False
    values = a.values or {}
    start = values.get("when") or a.starts_at or ""
    if not _date_only(start):
        return False
    a.proposed_start = f"{start}T{HOTEL_CHECK_IN}"
    end = values.get("endWhen") or ""
    a.proposed_end = f"{end}T{HOTEL_CHECK_OUT}" if _date_only(end) else None
    a.proposed_by = None                       # the server, not a person
    a.proposed_at = datetime.now(timezone.utc)
    return True


def clear_proposal(a) -> None:
    a.proposed_start = a.proposed_end = a.proposed_by = None
    a.proposed_at = None


def settle_after_recapture(a) -> None:
    """The commit upsert rewrote the firm times (§16.1): keep a pending
    proposal, unless the new firm time now equals it — then it's been booked as
    proposed and the proposal is spent. Safe to re-run."""
    if not has_proposal(a):
        return
    values = a.values or {}
    if (values.get("when") or "") == a.proposed_start and \
            (values.get("endWhen") or None) in (None, a.proposed_end):
        clear_proposal(a)
