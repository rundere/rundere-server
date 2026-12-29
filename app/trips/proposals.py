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

from datetime import datetime, timedelta, timezone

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


def is_cancelled(a) -> bool:
    """D-268: the person cancelled this item. It stays on the timeline, marked."""
    return getattr(a, "cancelled_at", None) is not None


def active(acts) -> list:
    """The items that haven't been cancelled (D-268): what a card's count and
    route codes, and the trip map, are made from."""
    return [a for a in acts if not is_cancelled(a)]


def counts(a) -> bool:
    """Whether planning uses this item: anything but a pure proposal (§16.1) or
    a cancelled item (D-268). A date-only hotel counts on its nights; a firm
    item with a pending proposal counts at its firm time until it's locked; an
    undated Note stays firm, as it always was (planning that needs a date skips
    it anyway)."""
    return not is_pure_proposal(a) and not is_cancelled(a)


def counting(acts) -> list:
    return [a for a in acts if counts(a)]


def plan_status(a) -> str:
    """`firm` or `proposed`, as the API reports it (§16.5). Cancelled is a
    separate flag (D-268), so this still says what the item was."""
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


# --------------------------------------------------------------- moving and locking (D-253)
# §16.3. Pure functions on one item, so the API (part 2), MCP (part 3) and the
# web timeline (part 4) move and lock in exactly the same way. Each raises
# NotAllowed when the item's state forbids the step; callers turn it into a 409.

class NotAllowed(ValueError):
    pass


_HOUR = timedelta(hours=1)


def parse_local(value: str | None) -> datetime | None:
    """A full `YYYY-MM-DDTHH:MM` local time, else None (date-only and junk)."""
    if not value or len(value) != 16 or not value.isascii():     # strptime reads any digits
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M")
    except ValueError:
        return None


def _fmt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M")


def is_day(value: str | None) -> bool:
    try:
        return bool(value) and len(value) == 10 and value.isascii() and bool(
            datetime.strptime(value, "%Y-%m-%d"))
    except ValueError:
        return False


def shown_start(a) -> str:
    """Where an editor sees the item: its proposed slot if it has one, else its
    firm time (§16.2, the trip page row)."""
    return getattr(a, "proposed_start", None) or a.starts_at or ""


def _refuse_note(a, what: str) -> None:
    if a.type == NOTE:
        raise NotAllowed(f"a Note is always firm and can't be {what} (§16.1)")


def _refuse_cancelled(a) -> None:
    if is_cancelled(a):
        raise NotAllowed("this item is cancelled; restore it first (D-268)")


REASON_MAX = 300


def clean_reason(text) -> str | None:
    """A cancellation reason as stored (D-268, D-269): the person's own words on
    one line, trimmed and cut to REASON_MAX. Empty = none given."""
    text = " ".join(str(text or "").split())
    return text[:REASON_MAX] or None


def cancel(a, *, by: str | None, reason=None) -> bool:
    """Cancel a timeline item (D-268): it stays where it is, marked, and counts
    for nothing. Nothing else about it changes, so `restore` is exact. A Note
    isn't a plan item and can't be cancelled. False when it already was (the
    first reason and time stand)."""
    if a.type == NOTE:
        raise NotAllowed("a Note can't be cancelled; delete it instead")
    if is_cancelled(a):
        return False
    a.cancelled_at = datetime.now(timezone.utc)
    a.cancelled_by = by
    a.cancel_reason = clean_reason(reason)
    return True


def restore(a) -> bool:
    """Undo `cancel`. False when it wasn't cancelled."""
    if not is_cancelled(a):
        return False
    a.cancelled_at = a.cancelled_by = a.cancel_reason = None
    return True


def place(day: str, *, after=None, before=None, day_start: str | None = None) -> str:
    """The proposed start a drop onto `day` gets (§16.3): an hour after the
    item it follows, an hour before the item it precedes, or the person's day
    start on an empty day. Kept within the day. A neighbour without a time on
    that day (date-only, or shown on another day) counts as the day start."""
    if not is_day(day):
        raise ValueError("day: YYYY-MM-DD")
    hhmm = day_start or DEFAULT_DAY_START
    base = datetime.strptime(f"{day}T{hhmm}", "%Y-%m-%dT%H:%M")
    floor = datetime.strptime(day, "%Y-%m-%d")
    ceiling = floor + timedelta(hours=23, minutes=59)

    def anchor(n) -> datetime:
        t = parse_local(shown_start(n))
        return t if t is not None and t.date() == floor.date() else base

    if after is not None:
        t = anchor(after) + _HOUR
    elif before is not None:
        t = anchor(before) - _HOUR
    else:
        t = base
    return _fmt(min(max(t, floor), ceiling))


def _current_span(a) -> timedelta | None:
    """The duration a move keeps: the proposal's, else the firm one's."""
    if has_proposal(a):
        s, e = parse_local(a.proposed_start), parse_local(a.proposed_end)
    else:
        v = a.values or {}
        s, e = parse_local(v.get("when") or a.starts_at), parse_local(v.get("endWhen"))
    return (e - s) if s and e and e >= s else None


def propose(a, start: str, end: str | None = None, *, by: str | None) -> None:
    """Write a proposal (a drag, Move to…, or an agent). Firm times are never
    touched. Without `end` the duration is kept: the end moves with the start."""
    _refuse_note(a, "moved")
    _refuse_cancelled(a)
    if is_day(start):
        # A date with no time yet (an agent's "sometime on the 3rd", or an
        # unlocked date-only booking): kept date-only, so a lock is exact.
        if end and not (is_day(end) and end >= start):
            raise ValueError("end: YYYY-MM-DD, not before start")
        a.proposed_start, a.proposed_end = start, end or None
        a.proposed_by = by
        a.proposed_at = datetime.now(timezone.utc)
        return
    s = parse_local(start)
    if s is None:
        raise ValueError("start: YYYY-MM-DDTHH:MM or YYYY-MM-DD")
    if end:
        e = parse_local(end)
        if e is None or e < s:
            raise ValueError("end: YYYY-MM-DDTHH:MM, not before start")
        new_end = _fmt(e)
    else:
        span = _current_span(a)
        new_end = _fmt(s + span) if span is not None else None
    a.proposed_start, a.proposed_end = _fmt(s), new_end
    a.proposed_by = by
    a.proposed_at = datetime.now(timezone.utc)


def keep_day(a, start: str) -> None:
    """The day view's guard (D-261): a move from an hour grid stays on the day
    the item is shown on now. Changing the day is the main timeline's job."""
    shown = shown_start(a)[:10]
    if not is_day(shown) or (start or "")[:10] != shown:
        raise NotAllowed("the day view can't move an item to another day (D-261)")


def lock(a) -> None:
    """Copy the proposed times into the firm ones and clear the proposal. The
    values dict is replaced, not edited, so the JSON column sees the change."""
    _refuse_note(a, "locked")
    _refuse_cancelled(a)
    if not has_proposal(a):
        raise NotAllowed("nothing proposed to lock")
    v = dict(a.values or {})
    v["when"] = a.proposed_start
    if a.proposed_end:
        v["endWhen"] = a.proposed_end
    elif (v.get("endWhen") or "") < a.proposed_start:
        v.pop("endWhen", None)        # an old end before the new start means nothing
    a.values = v
    a.starts_at = a.proposed_start
    clear_proposal(a)


def unlock(a, *, by: str | None) -> None:
    """Firm to proposed (§16.3 step 1): the firm times move into the proposal
    (a pending proposal wins: it's the newer intent) and the firm ones are
    cleared, so the item stops counting but stays on its day. A date-only firm
    time stays date-only, so a lock brings it back exactly."""
    _refuse_note(a, "unlocked")
    _refuse_cancelled(a)
    if not has_firm_date(a):
        raise NotAllowed("this item is already a proposal")
    v = dict(a.values or {})
    if not has_proposal(a):
        a.proposed_start = v.get("when") or a.starts_at
        a.proposed_end = v.get("endWhen") or None
        a.proposed_by = by
        a.proposed_at = datetime.now(timezone.utc)
    v.pop("when", None)
    v.pop("endWhen", None)
    a.values = v
    a.starts_at = ""


def withdraw(a, *, unlock_first: bool = False, by: str | None = None) -> str:
    """`DELETE …/proposal` (§16.5). On a firm item: discard the proposal, never
    the booking. On a pure proposal: move it to Unscheduled. With
    `unlock_first` a firm item is unlocked and then unscheduled, in that order
    (the two-click shortcut). Returns what happened: discarded | unscheduled."""
    _refuse_note(a, "unscheduled")
    _refuse_cancelled(a)
    if unlock_first and has_firm_date(a):
        unlock(a, by=by)
    clear_proposal(a)
    return "unscheduled" if is_pure_proposal(a) else "discarded"
