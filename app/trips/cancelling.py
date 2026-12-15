"""Run·dere — a cancelled trip (D-269, SPEC-8 §19.2).

A person calls a trip off without deleting it. Only the trip row is marked
(`cancelled_at`, `cancelled_by`, `cancel_reason`); its timeline, costs, packing,
Discover and files stay exactly as they were, and the status that
`nextup.date_status` derives from the dates becomes "cancelled", so Home, Next
up, the theme and auto-filing leave it alone. Restoring clears the three
columns and nothing else, so it comes back as it was, including any item that
was already cancelled on its own (D-268).

The reason is the person's own words (`proposals.clean_reason`). The web, the
API and MCP all go through these two functions.
"""
from __future__ import annotations

from datetime import datetime, timezone

from app.trips.proposals import clean_reason


def is_cancelled(trip) -> bool:
    return getattr(trip, "cancelled_at", None) is not None


def cancel_trip(trip, *, by: str | None, reason=None) -> bool:
    """Mark the trip cancelled. False when it already was: the first reason and
    time stand until it's restored."""
    if is_cancelled(trip):
        return False
    trip.cancelled_at = datetime.now(timezone.utc)
    trip.cancelled_by = by
    trip.cancel_reason = clean_reason(reason)
    return True


def restore_trip(trip) -> bool:
    """Undo `cancel_trip`. False when it wasn't cancelled."""
    if not is_cancelled(trip):
        return False
    trip.cancelled_at = trip.cancelled_by = trip.cancel_reason = None
    return True
