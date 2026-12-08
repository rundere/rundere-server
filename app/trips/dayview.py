"""Run·dere 5.1 — the day view: one day of the timeline as an hour grid
(SPEC-8 §16.7, D-261, YONDER-418).

Pure layout, no database: the route hands over the items the person may see
(scope.visible_activities), each with the start and end they see it at — the
proposal's for an editor, the firm one's for a viewer (§16.2) — and this works
out where each one goes on the grid:

- **Timed, starting on the day** → a block on the hours, from its start to its
  end (to midnight if it ends on a later day; an hour if it has no end).
- **Date-only on the day, or a later day of a multi-day item** → the **All
  day** strip above the hours (owner, 2026-12-08: a multi-day item shows on
  every day it spans, "night 2" for a hotel, "until 11:00 AM" on its last).
- **Overlapping blocks** share the width side by side (§16.1: several items can
  be proposed for one slot).

Times are the stored local `YYYY-MM-DD[THH:MM]` strings, compared as text and
never converted through a timezone.
"""
from __future__ import annotations

from datetime import date

DAY_MINUTES = 24 * 60
DEFAULT_LENGTH = 60      # a block with no end is drawn an hour long
SNAP = 15                # the web grid's step and shortest block (owner, 2026-12-08)


def _minutes(value: str) -> int | None:
    """HH:MM of a full local time as minutes after midnight, else None."""
    if not value or len(value) != 16 or value[10] != "T":
        return None
    try:
        h, m = int(value[11:13]), int(value[14:16])
    except ValueError:
        return None
    return h * 60 + m if 0 <= h < 24 and 0 <= m < 60 else None


def _days_between(a: str, b: str) -> int:
    try:
        return (date.fromisoformat(b[:10]) - date.fromisoformat(a[:10])).days
    except ValueError:
        return 0


def _lanes(blocks: list[dict]) -> None:
    """Side by side where times overlap: each block gets a `lane` and the
    `lanes` of its cluster (a run of blocks that overlap one another)."""
    blocks.sort(key=lambda b: (b["top"], -b["bottom"]))
    cluster: list[dict] = []
    ends: list[int] = []                     # the bottom of each lane in the cluster
    cluster_bottom = -1

    def close():
        for b in cluster:
            b["lanes"] = len(ends)

    for b in blocks:
        if cluster and b["top"] >= cluster_bottom:
            close()
            cluster, ends = [], []
        for i, bottom in enumerate(ends):
            if bottom <= b["top"]:
                b["lane"], ends[i] = i, b["bottom"]
                break
        else:
            b["lane"] = len(ends)
            ends.append(b["bottom"])
        cluster.append(b)
        cluster_bottom = max(cluster_bottom, b["bottom"])
    close()


def layout(day: str, items: list[dict]) -> dict:
    """`items`: dicts with `start` and `end` (as the person sees them), the
    card's `row`, and `end_label` (the end as a person reads it). Returns `blocks` (on the hours, with `top`/`bottom` in
    minutes and their lane) and `all_day` (with a `note` such as "night 2"),
    each carrying its row, in time order."""
    blocks: list[dict] = []
    all_day: list[dict] = []
    for it in items:
        start, end, row = it.get("start") or "", it.get("end") or "", it["row"]
        if not start:
            continue                               # Unscheduled and undated Notes
        first = start[:10] == day
        later = start[:10] < day and end[:10] >= day
        if not first and not later:
            continue
        top = _minutes(start) if first else None
        if first and top is not None:
            if end[:10] == day and _minutes(end) is not None and _minutes(end) > top:
                bottom = _minutes(end)
            elif end[:10] > day:
                bottom = DAY_MINUTES               # runs past midnight
            else:
                bottom = min(top + DEFAULT_LENGTH, DAY_MINUTES)
            blocks.append({"row": row, "top": top, "bottom": max(bottom, top + SNAP),
                           "first_day": True})
            continue
        note = ""
        if later:
            n = _days_between(start, day) + 1
            if end[:10] == day:
                until = _minutes(end)
                note = (f"until {it.get('end_label') or end[11:16]}" if until is not None
                        else "check-out" if row.get("type") == "lodging" else "last day")
            elif row.get("type") == "lodging":
                note = f"night {n}"
            else:
                note = f"day {n}"
        all_day.append({"row": row, "note": note, "first_day": first})
    _lanes(blocks)
    return {"blocks": blocks, "all_day": all_day}

