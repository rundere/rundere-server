"""Root dashboard (3.8.1) — the service's front door.

Before this, the app answered only under /review, /capture, /trips and /admin —
the bare domain (`rundere.home.example`) had no handler for `/` and 404'd. This
gives the root a server-rendered landing page: the three daily surfaces
(Capture, Review, Trips), the trip coming up next, and a live snapshot of what's
moving through the capture pipeline. Pipeline counts are read through the review
queue's own bucket logic (`app.review.routes`) so the dashboard and the queue
can never disagree on what "3 need you" means.
"""
from __future__ import annotations

import logging
from datetime import date
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from app import scope
from app.config import settings
from app.db import get_session
from app.models import IngestBatch, Trip

log = logging.getLogger("yonder.dashboard")
router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "review" / "templates"))
from app.icons import install as _install_icons  # noqa: E402
_install_icons(templates)


def _trip_status(t: Trip, today: str, statuses: dict | None = None) -> str:
    """The caller's item-aware status when it has one (`nextup.trip_statuses`,
    D-255), else the dates alone."""
    from app.trips import nextup
    return (statuses or {}).get(t.id) or nextup.date_status(t, today)


def _next_trip(trips: list[Trip], today: str, statuses: dict | None = None) -> dict | None:
    """The trip to feature: one already under way, else the soonest upcoming
    one. A trip with no start date can never be "next" — nothing to count down
    to — so it's excluded rather than shown with a blank date. A trip whose last
    day's timeline is done (`statuses`, D-255) is over and gives way."""
    dated = [t for t in trips if t.start_date]
    current = [t for t in dated if _trip_status(t, today, statuses) == "inprogress"]
    upcoming = sorted((t for t in dated if _trip_status(t, today, statuses) == "upcoming"),
                      key=lambda t: t.start_date)
    t = (current or upcoming or [None])[0]
    if t is None:
        return None
    in_progress = t in current
    days_until = None if in_progress else (
        date.fromisoformat(t.start_date) - date.fromisoformat(today)).days
    return {"id": t.id, "name": t.name, "start": t.start_date, "end": t.end_date,
            "in_progress": in_progress, "days_until": days_until}


def viewer_moments(session: Session, trips: list[Trip], now: str, user=None):
    """(next moment, in-progress moments) over the viewer's activities on `trips`
    (app/trips/nextup.py, YONDER-177 / D-172). Shared by Home and /api/v1/dashboard.

    The activities are the VIEWER'S: one tagged to other travellers on a shared trip
    is never their "next up" (app/trips/who.py: no tags = everyone). A signed-in user
    not linked to a traveller identity sees only the untagged ones. `user=None`
    (auth off) filters nothing. Anything that began more than 60 days ago is left
    out of the query: it can't be the next thing, and a booking that long isn't
    what the card is for."""
    from app.trips import nextup
    return nextup.plan(viewer_activities(session, trips, now, user), now)


def viewer_activities(session: Session, trips: list[Trip], now: str, user=None) -> list:
    """The viewer's own activities on `trips` that can still matter at `now` (see
    `viewer_moments`). /api/v1/dashboard fetches them once for both `next_activity`
    and `upcoming` (YONDER-250)."""
    from datetime import timedelta

    from app.models import TripActivity
    ids = [t.id for t in trips if t.cancelled_at is None]   # D-269: a cancelled trip has no next
    if not ids:
        return []
    cutoff = (date.fromisoformat(now[:10]) - timedelta(days=60)).isoformat()
    from app.trips import proposals
    # D-252: Next up is firm items only (a dated item always is; kept explicit).
    acts = proposals.counting(session.query(TripActivity)
                              .filter(TripActivity.trip_id.in_(ids),
                                      TripActivity.starts_at >= cutoff).all())
    if user is not None and acts:
        from app.trips import who
        tags = who.activity_map(session, [a.id for a in acts])
        me = getattr(user, "traveler_id", None)
        acts = [a for a in acts if not tags.get(a.id) or (me is not None and me in tags[a.id])]
    return acts


def _when_words(at: str, today: str) -> str:
    """"TODAY 22:00", "TOMORROW 09:00", "IN 12 DAYS" — the overline's tail."""
    days = (date.fromisoformat(at[:10]) - date.fromisoformat(today)).days
    hm = f" {at[11:16]}" if len(at) >= 16 else ""
    if days <= 0:
        return f"TODAY{hm}"
    if days == 1:
        return f"TOMORROW{hm}"
    return f"IN {days} DAYS"


def _next_up(session: Session, trips: list[Trip], today: str, user=None,
             now: str | None = None, statuses: dict | None = None) -> dict | None:
    """The design's Next-up card (one per screen): the soonest MOMENT still ahead on
    the viewer's timeline — a departure, a check-in, a drop-off (YONDER-177, D-172) —
    so a multi-day rental no longer holds the card while the hotel check-in two hours
    later waits behind it. A flight departure keeps the route layout with mono airport
    codes (only real 3-letter codes); anything else shows its title. What's under way
    goes in `in_progress`, under the card. With nothing timed ahead, the featured trip
    itself. `overline` is the Runway-coloured line ("NEXT UP · CHECK-IN · TODAY 22:00")."""
    import re

    from app.trips import nextup
    from app.trips import types as activity_types
    if now is None:
        # Tests and callers pinning `today` get the start of that day.
        now = nextup.now_key() if today == date.today().isoformat() else today + "T00:00"
    nxt, under_way = viewer_moments(session, trips, now, user)
    names = {t.id: t.name for t in trips}

    def _brief(m) -> dict:
        a = m.activity
        t = activity_types.get_type(a.type)
        return {"title": t.title(a.values or {}) or t.label, "label": nextup.label(m),
                "at": m.at.replace("T", " "), "trip_id": a.trip_id,
                "trip_name": names.get(a.trip_id, "")}

    in_progress = [_brief(m) for m in under_way]
    if nxt is not None:
        a = nxt.activity
        v = a.values or {}
        brief = _brief(nxt)
        when = _when_words(nxt.at, today)
        code = re.compile(r"^[A-Z]{3}$")
        frm, to = str(v.get("from") or "").strip().upper(), str(v.get("to") or "").strip().upper()
        if a.type == "flight" and nxt.edge == "start" and code.match(frm) and code.match(to):
            return {"kind": "flight", "overline": f"NEXT UP · FLIGHT · {when}",
                    "from": frm, "to": to,
                    "flight_number": v.get("flight_number") or v.get("flightNumber") or "",
                    "departs": brief["at"], "trip_id": a.trip_id,
                    "trip_name": brief["trip_name"], "in_progress": in_progress}
        t = activity_types.get_type(a.type)
        return {"kind": "activity", "overline": f"NEXT UP · {brief['label'].upper()} · {when}",
                "title": brief["title"], "subtitle": t.subtitle(v) or "",
                "label": brief["label"], "at": brief["at"], "trip_id": a.trip_id,
                "trip_name": brief["trip_name"], "in_progress": in_progress}
    featured = _next_trip(trips, today, statuses)
    if featured is None:
        return None
    if featured["in_progress"]:
        overline = "NOW · TRIP IN PROGRESS"
    else:
        d = featured["days_until"]
        overline = f"NEXT UP · TRIP · IN {d} DAY{'S' if d != 1 else ''}"
    return {"kind": "trip", "overline": overline, "trip_id": featured["id"],
            "trip_name": featured["name"], "start": featured["start"], "end": featured["end"],
            "in_progress": in_progress}


def greeting_name(session: Session, user) -> str:
    """Who Home greets (YONDER-218): the first name of the person's traveller
    ("Kenji" from "Kenji Nakamura"), not their username; the username only when
    no traveller is linked."""
    if user is None:
        return ""
    from app.models import TravelerIdentity
    tid = getattr(user, "traveler_id", None)
    t = session.get(TravelerIdentity, tid) if tid is not None else None
    full = (t.display_name if t else "") or ""
    return full.split()[0] if full.strip() else (getattr(user, "username", "") or "")


def day_part(hour: int) -> str:
    return "morning" if hour < 12 else "afternoon" if hour < 18 else "evening"


def _greeting(name: str = "", now=None) -> str:
    """"Good evening, Ada" — the Home header's opening line. The server clock is
    only the first guess: it may run on UTC, so the page re-reads the hour from
    the viewer's own clock (dashboard.html, YONDER-218)."""
    from datetime import datetime
    part = day_part((now or datetime.now()).hour)
    return f"Good {part}, {name}" if name else f"Good {part}"


def _queue_preview(session: Session, user=None, limit: int = 4) -> list[dict]:
    """The Home review-queue panel: what needs you first, then what is ready to approve.
    Same views as /review (scoped to the caller), so the panel and the queue agree."""
    from app.review.routes import _all_views
    views = _all_views(session, user)
    order = {"attention": 0, "ready": 1}
    rows = sorted((v for v in views if v["bucket"] in order), key=lambda v: order[v["bucket"]])
    return [{"id": v["id"], "bucket": v["bucket"], "kind": v["kind"], "headline": v["headline"],
             "subline": v["subline"]} for v in rows[:limit]]


def _trip_cards(session: Session, trips: list[Trip], today: str, limit: int = 4, user=None,
                statuses: dict | None = None) -> list[dict]:
    """Upcoming-trips grid: trips under way first, then the soonest upcoming ones, with
    the same display fields as the Trips list cards (codes, when, item count)."""
    from app.models import TripActivity
    from app.trips.routes import _trip_display, packing_progress
    rank = {"inprogress": 0, "upcoming": 1}
    live = sorted((t for t in trips if t.start_date and _trip_status(t, today, statuses) in rank),
                  key=lambda t: (rank[_trip_status(t, today, statuses)], t.start_date))[:limit]
    acts: dict[str, list] = {t.id: [] for t in live}
    if live:
        for a in session.query(TripActivity).filter(TripActivity.trip_id.in_(list(acts))).all():
            acts[a.trip_id].append(a)
        # D-252: the card from what this person sees, as on the trips list.
        loaded = scope.Loaded(session, user, live)
        acts = {t.id: scope.visible_activities(session, user, t, acts[t.id], loaded)
                for t in live}
    pack = packing_progress(session, [t.id for t in live], user)
    return [_trip_display(t, sorted(acts[t.id], key=lambda a: a.starts_at or ""), today, pack.get(t.id),
                          _trip_status(t, today, statuses))
            for t in live]


def _pipeline_counts(session: Session, user=None) -> dict:
    # Reuse the review queue's own bucket logic — a fresh reimplementation here
    # would inevitably drift from what "Needs you: 3" means on /review. Scoped to
    # the user's own captures (Phase 2) so the two surfaces still agree.
    from app.review.routes import _all_views, _counts
    return _counts(_all_views(session, user))


def _capture_activity(session: Session, today: str, user=None) -> dict:
    q = session.query(IngestBatch)
    if not scope.unrestricted(user):
        q = q.filter(scope.batch_filter(user, support=False))   # own + open (D-267)
    rows = q.all()
    return {
        "today": sum(1 for b in rows
                     if b.received_at and b.received_at.date().isoformat() == today),
        "awaiting": sum(1 for b in rows if b.status == "received"),
        "needs_review": sum(1 for b in rows if b.status == "needs_review"),
        "total": len(rows),
    }


@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request, session: Session = Depends(get_session)):
    from app import access_review, clock, demo, households, managed_accounts
    from app.trips import nextup
    from app import linked_trips
    from app.trips.routes import preference_questions, share_requests
    user = scope.user_of(request)
    # Everything here runs on the viewer's own clock (YONDER-219, D-187).
    now = clock.now_for(session, user)
    today = now.date().isoformat()
    # Home is the viewer's own: never trips seen only through support (D-267).
    trips = session.query(Trip).filter(scope.trip_filter(session, user, support=False)).all()
    # Over once the last day's timeline is done, not at midnight (D-255).
    statuses = nextup.trip_statuses(session, trips, nextup.now_key(now), user)
    # A trip only the household shows them (D-300) is in the Trips list, and not theirs
    # to count down to.
    total, theirs = len(trips), scope.household_trip_ids(session, user)
    trips = [t for t in trips if t.id not in theirs]
    upcoming_count = sum(1 for t in trips
                         if t.start_date and _trip_status(t, today, statuses) == "upcoming")
    return templates.TemplateResponse(request, "dashboard.html", {
        "access_due": access_review.due(session, user, passed=user is not None
                                           and user.passed_second_step),        # SPEC-17 §3.2 (D-287)
        "removed": managed_accounts.removed(session, user),    # D-299
        "share_requests": share_requests(session, user),       # D-285
        "linked_notices": linked_trips.notices(session, user),  # SPEC-14 §6.3
        "preference_questions": preference_questions(session, user, trips),    # D-289
        "household_invites": ([] if scope.household_of(session, user) is not None
                              else households.incoming(session, user)),    # SPEC-16 §6
        "link_requests": (
            households.link_requests(session, user)
            if scope.is_household_manager(session, user) and not demo.read_only() else []),
        "next_trip": _next_trip(trips, today, statuses),
        "next_up": _next_up(session, trips, today, user, now=nextup.now_key(now),
                            statuses=statuses),
        "greeting": _greeting(greet_name := greeting_name(session, user), now),
        "greeting_name": greet_name,
        # With a profile time zone the server's greeting is right; without one,
        # the page corrects it from the browser's clock.
        "greeting_tz_set": clock.zone_for(session, user) is not None,
        "queue": _queue_preview(session, user),
        "trip_cards": _trip_cards(session, trips, today, user=user, statuses=statuses),
        "counts": _pipeline_counts(session, user),
        "capture": _capture_activity(session, today, user),
        "trip_count": total,
        "upcoming_count": upcoming_count,
        "version": settings.app_version,
    })
