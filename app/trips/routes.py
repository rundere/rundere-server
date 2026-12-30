"""Trips — Yonder 2.0's in-house trip manager (D-18 lineage: server-rendered
HTMX + Jinja, no build step, nothing extra to deploy).

The design's client-side component is translated here to plain endpoints: the
list and timeline are GET renders; create/edit/delete post and answer with an
`HX-Redirect` back to the page they belong on (a management surface used a few
times a week does not need optimistic partial juggling — a clean reload is
simpler and never leaves a stale half-swapped view). Only the live search /
filter and the modals swap partials.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape
from sqlalchemy import func, text
from sqlalchemy.orm import Session
from starlette.datastructures import FormData

from app import authn, places as places_svc, scope
from app.config import settings
from app.db import get_session
from app.forms import form_data
from app.models import (DiscoveryExclusion, DiscoveryFinding, DiscoveryRun, Trip,
                        TripActivity, TravelerIdentity, TripTraveler)
from app.trips import proposals, types as activity_types
from app.trips.enrich import prepare_activity
from app.trips import who

log = logging.getLogger("yonder.trips")
router = APIRouter(prefix="/trips")
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
from app.icons import install as _install_icons  # noqa: E402
_install_icons(templates)
# Let Trips templates {% include %} the shared global header (_appheader.html)
# that lives with the review templates, so all surfaces keep one header.
from jinja2 import ChoiceLoader, FileSystemLoader  # noqa: E402

templates.env.loader = ChoiceLoader([
    FileSystemLoader(str(Path(__file__).parent / "templates")),
    FileSystemLoader(str(Path(__file__).parent.parent / "review" / "templates")),
])

STATUS_LABELS = [("inprogress", "In progress"), ("upcoming", "Upcoming"),
                 ("past", "Past")]
# The list's two tabs. "Upcoming" also holds in-progress (and undated) trips;
# "Past" is grouped by year so a long history stays scannable.
# "Cancelled" (D-269) is offered only while the person has a cancelled trip.
TRIP_TABS = [("upcoming", "Upcoming"), ("past", "Past"), ("cancelled", "Cancelled")]

_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep",
           "Oct", "Nov", "Dec"]


# ----------------------------------------------------------------- formatting

def _parse_dt(s: str | None) -> datetime | None:
    """Parse a `datetime-local`/ISO value tolerantly (date-only ok)."""
    if not s:
        return None
    raw = str(s).strip().replace(" ", "T")
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw[:len(fmt) + 2] if fmt.endswith("S") else raw, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


def _fmt_ampm(dt: datetime) -> str:
    h = dt.hour % 12 or 12
    ampm = "AM" if dt.hour < 12 else "PM"
    return f"{h}:{dt.minute:02d} {ampm}"


def fmt_date(iso: str | None) -> str:
    """'2026-08-15' -> 'Aug 15, 2026'. Accepts a full datetime too."""
    dt = _parse_dt(iso)
    return f"{_MONTHS[dt.month - 1]} {dt.day}, {dt.year}" if dt else ""


def fmt_datetime(iso: str | None) -> str:
    dt = _parse_dt(iso)
    if not dt:
        return ""
    if "T" not in str(iso):                      # date-only, no clock time
        return fmt_date(iso)
    return f"{_MONTHS[dt.month - 1]} {dt.day}, {_fmt_ampm(dt)}"


def fmt_time_only(iso: str | None) -> str:
    dt = _parse_dt(iso)
    if not dt or "T" not in str(iso):
        return ""
    return _fmt_ampm(dt)


def fmt_date_short(iso: str | None) -> str:
    dt = _parse_dt(iso)
    return f"{_MONTHS[dt.month - 1]} {dt.day}" if dt else ""


# ----------------------------------------------------------------- status

def trip_status(t: Trip, today: str) -> str:
    """The date-only status. The Trips list and Home use `nextup.trip_statuses`,
    which also ends a trip once its last day's timeline is done (D-255)."""
    from app.trips import nextup
    return nextup.date_status(t, today)


_IATA = re.compile(r"^[A-Z]{3}$")


def trip_route_codes(activities, limit: int | None = 4) -> list[str]:
    """The airport codes a trip's flights visit, in flight order and without repeats
    (LHR, NRT, KIX) — what the design's trip card shows as mono codes. Only real
    3-letter codes; a free-text place never becomes a code. `limit=None` = all."""
    codes: list[str] = []
    for a in sorted((a for a in activities if a.type == "flight"),
                    key=lambda a: a.starts_at or ""):
        for key in ("from", "to"):
            c = str((a.values or {}).get(key) or "").strip().upper()
            if _IATA.match(c) and c not in codes:
                codes.append(c)
    return codes if limit is None else codes[:limit]


def trip_when(t: Trip, today: str, status: str | None = None) -> str:
    """Relative timing for a trip card: "In progress", "in 12 days", "ended 3 days ago".
    `status` is the caller's (D-255: a trip whose last day's timeline is done is past
    that same day, "ended today")."""
    st = status or trip_status(t, today)
    if st == "cancelled":
        return "Cancelled"
    if st == "inprogress":
        return "In progress" if t.start_date else "No dates"
    ref = t.start_date if st == "upcoming" else (t.end_date or t.start_date)
    try:
        days = abs((date.fromisoformat(ref[:10]) - date.fromisoformat(today)).days)
    except (TypeError, ValueError):
        return ""
    if days == 0 and st == "past":
        return "ended today"
    unit = "day" if days == 1 else "days"
    return f"in {days} {unit}" if st == "upcoming" else f"ended {days} {unit} ago"


def packing_progress(session: Session, trip_ids, user=None) -> dict[str, dict]:
    """{trip_id: {packed, total, pct}} for the viewer's own packing lists (D-123: packing
    is per-user, so a shared trip never shows someone else's progress). Trips with no
    packing items are absent. `omitted` and `removed` lines don't count toward total."""
    ids = list(trip_ids)
    if not ids:
        return {}
    uid = user.id if user else None
    rows = (session.query(PackingItem.trip_id, PackingItem.status)
            .filter(PackingItem.trip_id.in_(ids), PackingItem.user_id == uid,
                    PackingItem.status.in_(("draft", "packed"))).all())
    out: dict[str, dict] = {}
    for tid, status in rows:
        d = out.setdefault(tid, {"packed": 0, "total": 0, "pct": 0})
        d["total"] += 1
        d["packed"] += status == "packed"
    for d in out.values():
        d["pct"] = round(100 * d["packed"] / d["total"])
    return out


def _trip_display(t: Trip, activities=(), today: str | None = None, packing=None,
                  status: str | None = None) -> dict:
    notes = (t.notes or "").strip()
    today = today or date.today().isoformat()
    activities = proposals.active(activities)    # D-268: a cancelled item isn't counted
    return {
        "id": t.id, "name": t.name,
        "cancelled": t.cancelled_at is not None,
        "cancel_reason": t.cancel_reason or "",
        "start_display": fmt_date(t.start_date) or "—",
        "end_display": fmt_date(t.end_date) or "—",
        "notes_preview": notes or "—",
        "codes": trip_route_codes(activities),
        "when": trip_when(t, today, status),
        "item_count": len(activities),
        "packing": packing,
        "range_short": " – ".join(x for x in (fmt_date_short(t.start_date),
                                              fmt_date_short(t.end_date)) if x),
    }


def _list_context(session: Session, q: str, status: str, user=None,
                  support: bool = False, managed: bool = False) -> dict:
    from app import clock
    from app.trips import nextup
    now = nextup.now_key(clock.now_for(session, user))  # the viewer's own clock (D-187)
    today = now[:10]
    tab = status if status in ("past", "cancelled") else "upcoming"   # default: Upcoming
    # Phase 2: only trips the user may see (own + open + shared); no-op when
    # auth is off. An admin's list is their own; the trips of people who let
    # admins look (support access, D-211) join it only when the toggle is on
    # (D-267), and the toggle is offered only while someone's access is live.
    from sqlalchemy import exists
    from app.models import User as _User
    support_offer = bool(user is not None and scope.is_admin(user) and session.query(
        exists().where(_User.id.in_(scope.sharing_owner_ids()),
                       _User.id != user.id)).scalar())
    support = support and support_offer
    # The same for the trips of the accounts they manage (SPEC-16 §4.1).
    managed_offer = bool(scope.managed_owner_ids(session, user))
    managed = managed and managed_offer
    trips = session.query(Trip).filter(scope.trip_filter(session, user, support=support,
                                                         managed=managed)).all()
    total = len(trips)
    ql = q.lower().strip()
    if ql:
        trips = [t for t in trips if ql in (t.name or "").lower()]
    # A trip whose last day's timeline is done is past already (D-255, YONDER-420).
    statuses = nextup.trip_statuses(session, trips, now, user)
    annotated = [(t, statuses[t.id]) for t in trips]
    # D-269: Upcoming holds everything that is neither past nor cancelled.
    in_tab = {k: [(t, st) for (t, st) in annotated
                  if (st if st in ("past", "cancelled") else "upcoming") == k]
              for k, _ in TRIP_TABS}
    if tab == "cancelled" and not in_tab["cancelled"]:
        tab = "upcoming"                      # nothing cancelled (any more): back to the default

    acts_by_trip: dict[str, list] = {}
    loaded = scope.Loaded(session, user, trips)
    if managed:
        scope.note_managed_list(user, trips, loaded)
    if trips:
        for a in (session.query(TripActivity)
                  .filter(TripActivity.trip_id.in_([t.id for t in trips])).all()):
            acts_by_trip.setdefault(a.trip_id, []).append(a)
        # D-252: the card's count and route codes from what this person sees.
        acts_by_trip = {t.id: scope.visible_activities(session, user, t, acts_by_trip[t.id],
                                                       loaded)
                        for t in trips if t.id in acts_by_trip}

    pack = packing_progress(session, [t.id for t in trips], user)
    from app import link_client, linked_trips
    links = linked_trips.for_trips(session, trips)           # SPEC-14 §6.2

    def disp(t):
        d = _trip_display(t, acts_by_trip.get(t.id, ()), today, pack.get(t.id),
                          statuses[t.id])
        # The card's pencil only where the edit would be accepted: not a
        # view-only share (D-122), not a demo server (D-198, YONDER-261).
        d["can_edit"] = scope.can_edit_trip(session, user, t, loaded)
        link = links.get(t.id)
        d["hosted_on"] = link_client.host_name(link.host_url) if link is not None else None
        d["not_updating"] = link is not None and link.state != linked_trips.OK
        d["managed_by_me"] = scope.managed_owner_name(session, user, t, loaded)
        d["by_support"] = support and scope._trip_by_support(session, user, t, loaded)
        return d

    # Last, under a heading of their own: a relative's trips don't bury the person's (D-300).
    household = [t for (t, _) in in_tab[tab] if t.id in loaded.household]
    in_order = {**in_tab, tab: [(t, st) for (t, st) in in_tab[tab]
                                if t.id not in loaded.household]}
    groups = []
    if tab == "upcoming":
        for key, label in STATUS_LABELS:
            if key == "past":
                continue
            # In progress first, then upcoming — both ascending by start.
            members = sorted((t for (t, st) in in_order[tab] if st == key),
                             key=lambda t: t.start_date or "")
            if members:
                groups.append({"label": label,
                               "trips": [disp(t) for t in members]})
    else:
        # Most recent first, one group per year.
        members = sorted((t for (t, _) in in_order[tab]),
                         key=lambda t: t.start_date or t.end_date or "", reverse=True)
        for t in members:
            year = (t.start_date or t.end_date or "")[:4] or "Undated"
            if not groups or groups[-1]["label"] != year:
                groups.append({"label": year, "trips": []})
            groups[-1]["trips"].append(disp(t))
    if household:
        household.sort(key=lambda t: t.start_date or t.end_date or "", reverse=tab != "upcoming")
        groups.append({"label": "Shared by your household",
                       "trips": [disp(t) for t in household]})

    other = "past" if tab == "upcoming" else "upcoming"
    return {
        "groups": groups,
        "has_visible": bool(groups),
        "has_any": total > 0,
        "search_no_results": total > 0 and not groups,
        "q": q, "status": tab,
        "support_offer": support_offer, "support": support,
        "managed_offer": managed_offer, "managed": managed,
        # What a tab's address keeps besides its own status.
        "asked": "".join(f"&{k}=true" for k, on in (("support", support), ("managed", managed))
                         if on),
        "tabs": [{"key": k, "label": l, "count": len(in_tab[k]), "active": k == tab}
                 for k, l in TRIP_TABS if k != "cancelled" or in_tab[k]],
        # When a search misses in this tab but hits in the other, say so.
        "other_tab": {"key": other, "label": dict(TRIP_TABS)[other],
                      "count": len(in_tab[other])},
    }


def _activity_display(a: TripActivity, tagged: list[int] | None = None,
                      names: dict[int, str] | None = None) -> dict:
    """`tagged` is who this activity is for ([]/None = everyone) and `names`
    the trip's roster (id -> name). Names are only shown when the activity is
    for part of a multi-traveller trip."""
    t = activity_types.get_type(a.type)
    names = names or {}
    who_ids = [tid for tid in (tagged or []) if tid in names]
    v = a.values or {}
    when = v.get("when") or ""
    end_when = v.get("endWhen") or ""
    multi_day = bool(when and end_when and when[:10] != end_when[:10])
    return {
        "id": a.id, "type": a.type, "type_label": t.label,
        "title": t.title(v), "subtitle": t.subtitle(v),
        "time_label": fmt_time_only(when),
        "multi_day": multi_day,
        "span_label": ("→ " + fmt_date_short(end_when)) if multi_day else "",
        "fields": activity_types.detail_fields(a.type, v),
        "map_url": activity_types.map_url(a.type, v),
        # The typed start ("Check-in: Apr 10, 3:00 PM") — the PDF pairs it with
        # the end field when there is one.
        "start_label": activity_types.time_labels(a.type)[0] or "Start",
        "start_display": fmt_datetime(when),
        "has_end": bool(end_when),
        "traveler_ids": who_ids,
        "traveler_names": [names[tid] for tid in who_ids],
        # D-268: cancelled by hand; the card is struck through, with the reason.
        "cancelled": proposals.is_cancelled(a),
        "cancel_reason": a.cancel_reason or "",
        "cancelled_on": fmt_date_short(a.cancelled_at.date().isoformat()) if a.cancelled_at else "",
        "can_cancel": a.type != proposals.NOTE and not proposals.is_cancelled(a),
        "geo": a.geo,                    # located points / route line (geo.py)
    }


def _plan_display(row: dict, a: TripActivity, people: dict[str, str]) -> dict:
    """An editor's view of one item (SPEC-8 §16.4, D-252): where its proposal
    puts it, the firm time it would replace, who proposed it, and which of
    lock / unlock / move / unschedule apply. Viewers never get here, so their
    rows stay exactly as before: firm times only (§16.2)."""
    start, end = a.proposed_start, a.proposed_end
    note = a.type == proposals.NOTE
    pure = proposals.is_pure_proposal(a)
    firm_when = (a.values or {}).get("when") or ""
    if proposals.has_proposal(a):
        state = "proposed" if pure else "change"
    else:
        state = "note" if note else ("unscheduled" if pure else "firm")
    gone = proposals.is_cancelled(a)       # D-268: a cancelled item is only restored
    row.update({"plan": state, "is_note": note, "is_pure": pure,
                "can_move": not note and not gone,
                "can_unlock": not note and not pure and not gone,
                "can_lock": not note and not gone and proposals.has_proposal(a),
                "proposed_start": start or "", "shown_start": proposals.shown_start(a),
                "was_label": "", "proposer": ""})
    if not proposals.has_proposal(a):
        return row
    # The card shows the proposed slot; the firm time it would replace is struck
    # through, with its date when the proposal moved it to another day.
    row["time_label"] = fmt_time_only(start)
    if firm_when and firm_when != start:
        row["was_label"] = (fmt_time_only(firm_when) if firm_when[:10] == start[:10]
                            else fmt_datetime(firm_when))
    multi = bool(end and end[:10] != start[:10])
    row["multi_day"] = multi
    row["span_label"] = ("→ " + fmt_date_short(end)) if multi else ""
    # A seeded hotel time has no proposer (§16.1): Run·dere suggested it.
    row["proposer"] = people.get(a.proposed_by, "") if a.proposed_by else "Run·dere"
    return row


def _roster_names(session: Session, trip_id: str) -> dict[int, str]:
    ids = who.roster_ids(session, trip_id)
    if not ids:
        return {}
    return {t.id: t.display_name for t in session.query(TravelerIdentity)
            .filter(TravelerIdentity.id.in_(ids)).all()}


def share_requests(session: Session, user) -> list[dict]:
    """Trips others ask to share with this person, for Trips and Home (D-285)."""
    from app import trip_sharing
    return [{**r, "when": " – ".join(fmt_date(d) for d in (r["start_date"], r["end_date"]) if d)}
            for r in trip_sharing.incoming(session, user)]


def _seen_on(at) -> str:
    """"today", "yesterday" or the date a linked server last asked, by the server's day."""
    if at is None:
        return ""
    at = at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at
    days = (datetime.now(timezone.utc).date() - at.astimezone(timezone.utc).date()).days
    return {0: "today", 1: "yesterday"}.get(days) or fmt_date(at.date().isoformat())


def link_context(session: Session, trip: Trip, user) -> dict | None:
    """The Sharing tab's links to other servers (SPEC-14 §5.3), for whoever decides
    who sees the trip. None for everyone else, and where there is nothing to show."""
    from app import trip_links
    from app.email import email_configured
    if not trip_links.can_control(user, trip):
        return None
    on, rows = trip_links.hosting(), trip_links.listing(session, trip)
    if not on and not rows:
        return None
    return {
        "on": on, "days": trip_links.CODE_DAYS, "can_email": email_configured(),
        "travellers": [{"id": t.id, "name": t.display_name}
                       for t in trip_links.travellers(session, trip)] if on else [],
        "rows": [{"id": r.id, "name": r.name, "role": r.role, "details": r.details,
                  "traveler_id": r.traveler_id, "joined": r.joined_at is not None,
                  "until": fmt_date_short(r.code_expires_at.date().isoformat())
                  if r.joined_at is None else "",
                  "guest_name": r.guest_name, "guest_server": r.guest_server,
                  "paused": trip_links.paused(session, r, trip),
                  "seen": _seen_on(r.last_seen_at)} for r in rows]}


def _sharing_context(session: Session, trip: Trip, user=None) -> dict:
    """Phase 2 (D-121/D-122): the "Sharing" panel data. None when auth is off.
    Two tiers: travellers-on-the-trip who are users get FULL access implicitly;
    explicit shares are VIEW-ONLY for non-travellers. Owner/admin manage shares.
    None too for a linked trip: its owner is on another server (SPEC-14 §6.2)."""
    if user is None or scope.is_linked(trip):
        return {"sharing": None}
    from app import demo, household_sharing, trip_sharing
    from app.models import TripMember, TripTraveler, User
    # Explicit view-only shares.
    members = (session.query(User).join(TripMember, TripMember.user_id == User.id)
               .filter(TripMember.trip_id == trip.id).order_by(User.username).all())
    # Travellers on this trip who are users → implicit full access.
    roster = session.query(TripTraveler.traveler_id).filter(TripTraveler.trip_id == trip.id,
                                                            scope.open_roster())
    traveller_users = session.query(User).filter(User.traveler_id.in_(roster)).all()
    owner = session.get(User, trip.owner_id) if trip.owner_id else None
    # Not on a demo server (D-198, YONDER-261): the share would be refused.
    can_share = scope.can_share_trip(user, trip) and not demo.read_only()

    through = household_sharing.marked(session, user, trip)
    waiting = household_sharing.waiting(session, trip)
    members = [u for u in members if u.id in through or u.id not in waiting]
    home = {uid for uid, _ in scope.household_people(session, user)}

    def people(users):
        return [{"id": u.id, "username": u.username, "via_household": u.id in through,
                 "waiting": u.id in waiting,
                 "household": u.id in home} for u in users]

    return {"sharing": {
        "owner": owner.username if owner else None,
        "is_open": trip.owner_id is None,
        "travellers": [u.username for u in traveller_users if u.id != trip.owner_id],
        "members": people(members),
        # Everyone on it is told (SPEC-16 §4.1). Not again for one who travels on it.
        "managers": [u.username for u in scope.managers_of(session, trip.owner_id)
                     if u.id not in {t.id for t in traveller_users}],
        "can_share": can_share,
        "household_sees": bool(through) and can_share,          # and they can stop it (D-300)
        # D-285: only people the owner knows; anyone else is asked, and the
        # requests are for whoever decides who sees the trip, nobody else.
        "add_choices": people(trip_sharing.choices(session, user, trip)) if can_share else [],
        "requests": ([{"id": r.id, "typed": r.typed,
                       "until": fmt_date_short(r.expires_at.date().isoformat())}
                      for r in trip_sharing.waiting(session, trip)] if can_share else []),
        "links": link_context(session, trip, user),
        # YONDER-186/165: an ownerless trip is admin-only until an admin gives
        # it an owner.
        "owner_choices": (people(session.query(User).filter(User.is_active.is_(True))
                                 .order_by(User.username).all())
                          if trip.owner_id is None and user.is_admin else []),
    }}


UNSCHEDULED, NOTES = "_unscheduled", "_notes"


def timeline_day_groups(session: Session, trip: Trip, acts=None, *,
                        proposals_shown: bool = False) -> list[dict]:
    """The timeline as day groups of display-ready activities — shared by the
    trip page and the PDF export. `acts` is what the caller may show: the
    person's visible items on the page, firm items in the PDF (D-252).

    With `proposals_shown` (the trip's editors, scope.sees_proposals) an item
    sits where its proposal puts it and carries its plan state (§16.4);
    otherwise everything is placed by its firm time, as the PDF and viewers
    need. Undated items go last: **Unscheduled** (pure proposals, D-252
    amending D-210), then **Notes** (an undated Note is firm, owner 2026-11-26)."""
    acts = list(trip_activities(session, trip.id) if acts is None else acts)
    at = proposals.shown_start if proposals_shown else (lambda a: a.starts_at or "")
    # Sort by the shown start; '' (undated) sorts to the end.
    acts.sort(key=lambda a: (at(a) or "￿"))
    names = _roster_names(session, trip.id)
    tags = who.activity_map(session, [a.id for a in acts]) if len(names) > 1 else {}
    people = who.author_names(session, acts) if proposals_shown else {}
    # SPEC-14 §9: the trip's own people see who changed what from another server.
    from app import link_edits, linked_edits
    versions = linked_edits.versions(session, trip) if proposals_shown else {}
    edits = (link_edits.last(session, trip) if proposals_shown and not scope.is_linked(trip)
             else {})
    day_groups: list[dict] = []
    index: dict[str, dict] = {}
    for a in acts:
        key = at(a)[:10] or (NOTES if a.type == proposals.NOTE else UNSCHEDULED)
        grp = index.get(key)
        if grp is None:
            grp = {"label": {UNSCHEDULED: "Unscheduled", NOTES: "Notes"}.get(key)
                   or fmt_date(key), "day": "" if key.startswith("_") else key,
                   "key": key, "activities": []}
            index[key] = grp
            day_groups.append(grp)
        row = _activity_display(a, tags.get(a.id), names)
        row["version"] = versions.get(a.id)
        if a.id in edits:
            e = edits[a.id]
            # Not that they are on another server: only the owner is shown the links (§5.3).
            row["link_edit"] = (f"{e['did']} by {e['by']} · "
                                f"{fmt_date_short(e['at'].date().isoformat())}")
        grp["activities"].append(_plan_display(row, a, people) if proposals_shown else row)
    # The sort put both undated groups after every day; Notes goes very last.
    day_groups.sort(key=lambda g: g["key"] == NOTES)
    return day_groups


def _detail_context(session: Session, trip: Trip, user=None) -> dict:
    al = _al_clients(session, user)
    notes = (trip.notes or "").strip()
    # D-199 (YONDER-185): a view-only share sees the trip without its edit
    # controls, packing or travellers' profile details. The server still refuses
    # its writes (scope.trip_or_none); this only stops offering them.
    my_role = scope.trip_role(session, user, trip) or "viewer"
    from app import linked_trips
    return {
        # The copy of a trip on another server (SPEC-14 §6), or None.
        "linked": linked_trips.view(session, trip),
        "my_role": my_role,
        # Whose trip it is, when they only see it for managing that account (D-286).
        "managed_by_me": scope.managed_owner_name(session, user, trip),
        # On a linked trip only the timeline can change (§9): the rest of the page is as
        # for a viewer.
        "view_only": my_role == "viewer" or scope.is_linked(trip),
        # No edit controls: a viewer, or anyone on a demo server (D-198), where
        # can_edit_trip is always false but every tab still shows.
        "read_only": not scope.can_edit_trip(session, user, trip),
        "timeline_read_only": not _edits_timeline(session, trip, user),
        # Their own Discover and packing, on a trip on another server (D-297).
        "plans_here": scope.plans_here(session, user, trip),
        "can_make_file": user is not None and my_role == "owner",      # D-276
        "trip": {
            "id": trip.id, "name": trip.name,
            "start_display": fmt_date(trip.start_date) or "—",
            "end_display": fmt_date(trip.end_date) or "—",
            "notes": notes, "has_notes": bool(notes),
            "cancelled": trip.cancelled_at is not None,
            "cancel_reason": trip.cancel_reason or "",
            "cancelled_on": (fmt_date_short(trip.cancelled_at.date().isoformat())
                             if trip.cancelled_at else ""),
            "adventurelog_collection_id": trip.adventurelog_collection_id,
            "adventurelog_url": _collection_url(trip.adventurelog_collection_id,
                                                al.public_url),
        },
        **_timeline_context(session, trip, user),
        "inbox_waiting": _inbox_waiting(session, trip, user),
        "linked_captures": _linked_captures(session, trip.id),
        **_push_state(trip, al),
        **_travelers_context(session, trip.id, user),
        **_discovery_context(session, trip.id, user.id if user else None),
        **_packing_context(session, trip.id, user),
        **_sharing_context(session, trip, user),
        **_costs_context(session, trip, user),
        "journal": _journal_context(session, trip, user),
        "pdf_topics": _pdf_topics(session, trip, user),
        "trip_map": _map_context(session, trip, user),
    }


def _timeline_context(session: Session, trip: Trip, user) -> dict:
    """What the Timeline tab draws (`_timeline.html`), on the page and in the
    fragment the move and lock routes answer with (§16.4)."""
    # D-252: a viewer never sees a pure proposal (scope.visible_activities), and
    # sees firm items at their firm times.
    sees = scope.sees_proposals(session, user, trip)
    day_groups = timeline_day_groups(session, trip, scope.visible_activities(session, user, trip),
                                     proposals_shown=sees)
    rows = [a for g in day_groups for a in g["activities"]]
    pending = [a["id"] for a in rows if a.get("can_lock")]
    can_drag = sees and _edits_timeline(session, trip, user)
    if can_drag:
        day_groups = _with_empty_days(trip, day_groups)
    return {
        "day_groups": day_groups,
        "can_drag": can_drag,
        # A linked trip's items are changed one at a time and never deleted from here.
        "through_host": scope.is_linked(trip),
        # §16.3: where a drop onto an empty day lands; the drag readout shows it.
        "day_start": (getattr(user, "day_start_time", None) or proposals.DEFAULT_DAY_START),
        "has_activities": bool(rows),
        "next_activity_id": _next_activity_id(session, trip, user),
        "sees_proposals": sees,
        # The proposals bar: what Lock all would lock, in timeline order, so
        # "next" can walk through them (§16.4). Hidden from viewers.
        "proposal_ids": pending if sees else [],
        "unscheduled_count": sum(1 for a in rows if a.get("plan") == "unscheduled"),
    }


def _trip_days(trip: Trip) -> list[date]:
    """The trip's days in order, first 120 at most; none without both dates.
    Counted out from the start, so a trip ending on the last day there is
    (9999-12-31) never steps past it."""
    from datetime import timedelta
    try:
        start, end = date.fromisoformat(trip.start_date), date.fromisoformat(trip.end_date)
    except (TypeError, ValueError):
        return []
    return [start + timedelta(days=n) for n in range(min((end - start).days + 1, 120))]


def _with_empty_days(trip: Trip, day_groups: list[dict]) -> list[dict]:
    """The trip's days with nothing on them yet, as empty groups in date order,
    so an item can be dragged onto an empty day (§16.3: it lands at the day
    start). Only for the people who can drag; nobody else needs them."""
    have = {g["day"] for g in day_groups}
    empty = [{"label": fmt_date(k), "day": k, "key": k, "activities": [], "empty": True}
             for k in (d.isoformat() for d in _trip_days(trip)) if k not in have]
    if not empty:
        return day_groups
    dated = sorted([g for g in day_groups if g["day"]] + empty, key=lambda g: g["day"])
    return dated + [g for g in day_groups if not g["day"]]


def _map_context(session: Session, trip: Trip, user) -> dict:
    """The Map tab's toggles and tiles (SPEC-8 §17, D-256). The data itself is
    fetched when the tab is first shown. Tiles come through the server's own
    route (D-218); with no tile template the map is drawn on a plain background."""
    from app import demo
    from app.places_map_web import map_enabled
    from app.trips import trip_map
    hidden = trip_map.clean_hidden(getattr(user, "trip_map_hidden", None)) if user else []
    return {"kinds": [{**k, "on": k["key"] not in hidden} for k in trip_map.kinds_out()],
            # D-252: the editors' proposals layer, a toggle beside the kinds.
            "proposals": scope.sees_proposals(session, user, trip),
            "proposals_on": trip_map.PROPOSALS not in hidden,
            "tiles": "/places/map/tiles/{z}/{x}/{y}.png" if map_enabled() else "",
            "attribution": settings.map_tile_attribution if map_enabled() else "",
            # Saved on the account when there is one to write to; with sign-in
            # off, or on the read-only demo (D-198), the browser keeps it instead.
            "saves": (user is not None and getattr(user, "id", None) is not None
                      and not demo.read_only())}


def _pdf_topics(session: Session, trip: Trip, user) -> list[dict]:
    """The Discover topic boxes under Export PDF (D-233): the person's own,
    so none for a viewer, who gets no Discover section anyway."""
    if not scope.can_edit_trip(session, user, trip):
        return []
    from app.trips import pdf               # pdf imports this module
    return pdf.briefing_topics(session, trip.id, user)


def _inbox_waiting(session: Session, trip: Trip, user) -> int:
    """D-200: the viewer's captures filed to this trip and still in the Inbox, for
    the header's "N waiting in Inbox" link (the Inbox stays where you approve)."""
    from app.review.routes import waiting_for_trip
    try:
        return waiting_for_trip(session, user, trip.id)
    except Exception:                       # pragma: no cover - a hint, never a failure
        return 0


def _next_activity_id(session: Session, trip: Trip, user) -> str | None:
    """The activity holding the trip's next moment for the viewer (D-172), whose
    node on the timeline is lit (YONDER-262, design README §6). The same rule and
    clock as Home's Next-up card, so the two always agree."""
    from app import clock
    from app.dashboard import viewer_moments
    from app.trips import nextup
    try:
        moment, _ = viewer_moments(session, [trip], nextup.now_key(clock.now_for(session, user)),
                                   user)
    except Exception:                       # pragma: no cover - decoration only
        return None
    return moment.activity.id if moment else None


def _journal_context(session: Session, trip: Trip, user) -> list[dict]:
    """The viewer's OWN journal entries linked to this trip (YONDER-215),
    grouped by the day they're about, newest first. Own-only, stricter than the
    Journal page's filter: sharing a trip never shows anyone else's journal —
    an admin's or a co-traveller's (D-134). Auth off (no user) is the single
    owner and sees every entry."""
    from app.models import JournalEntry
    q = session.query(JournalEntry).filter(JournalEntry.trip_id == trip.id)
    if user is not None:
        q = q.filter(JournalEntry.owner_id == user.id)
    from app import clock, journal as journal_svc
    mine = clock.zone_for(session, user) if user is not None else None
    groups: list[dict] = []
    for e in q.order_by(JournalEntry.entry_date.desc(), JournalEntry.captured_at.desc()):
        if not groups or groups[-1]["date"] != e.entry_date:
            groups.append({"date": e.entry_date, "display": fmt_date(e.entry_date) or e.entry_date,
                           "entries": []})
        groups[-1]["entries"].append({
            "id": e.id, "body": e.body or "",
            "time": journal_svc.local_time(e, mine),   # the writer's clock (D-224)
            "place": e.place_label or "",
            "tags": (e.values or {}).get("tags") or []})
    return groups


def _costs_context(session: Session, trip: Trip, user) -> dict:
    from app.trips.costs import costs_context       # costs.py imports this module
    return costs_context(session, trip, user)


def _linked_captures(session: Session, trip_id: str) -> list[dict]:
    """Captured review items linked to this Yonder trip (2.1.2). Read-only here —
    the link is made and unmade in the review queue's trip picker."""
    from app.models import TravelItem
    from app.review import summary as rs
    rows = (session.query(TravelItem)
            .filter(TravelItem.trip_id == trip_id)
            .order_by(TravelItem.created_at).all())
    out = []
    for c in rows:
        payload = (c.extraction or {}).get("payload") or {}
        out.append({"id": c.id, "kind": rs.kind_label(payload),
                    "headline": rs.headline(payload), "subline": rs.subline(payload)})
    return out


# --------------------------------------------------------------- travelers (3.2)
# Who is on this trip (D-94): a structured TripTraveler roster replacing the old
# free-text `traveling_with` hint. Discovery reads it for each person's profile
# and the `self` traveller's nationality (visa resolver).

_ROLE_LABELS = {"self": "You", "companion": "Companion"}


def _traveler_view(t: TravelerIdentity, role: str, has_account: bool = False,
                   left: bool = False) -> dict:
    """`left`: an account no longer linked entered their travel details, which are
    that account's alone (D-294), or they are closed here (`who.closed`)."""
    return {"id": t.id, "name": t.display_name, "kind": t.kind, "role": role,
            "role_label": _ROLE_LABELS.get(role, role.title()),
            "nationality": None if left else t.nationality, "generic": bool(t.generic),
            # D-199: can this person sign in (a linked account), or are they a
            # guest who is only on the roster?
            "has_account": has_account}


def discovery_travelers(session: Session, trip_id: str) -> list[TravelerIdentity]:
    """The trip's travellers that discovery/planning should CONSIDER: never a
    generic guest, a roster placeholder carrying no profile or nationality
    (D-100), and never someone with a login who hasn't said yes (D-289). Future
    resolvers read the roster through this helper so neither ever shapes a
    recommendation for someone else."""
    return who.preference_split(session, trip_id)[0]


def _viewer_uid(request) -> str | None:
    """Whose Discover/Packing this is (4.1): the signed-in user; None with auth
    off (the single-user mode those rows use)."""
    u = scope.user_of(request)
    return u.id if u else None


def _viewer_traveler(session: Session, request) -> TravelerIdentity | None:
    """The viewing person's traveller — their nationality, base currency and
    discovery profile shape their Discover tab. Auth off: the `self` traveller.
    A signed-in user with no traveller linked: None."""
    return _traveler_of(session, scope.user_of(request))


def _traveler_of(session: Session, user) -> TravelerIdentity | None:
    """_viewer_traveler for a known user (or None = auth off) — the API's way in."""
    if user is None:
        return _self_identity(session)
    tid = getattr(user, "traveler_id", None)
    return session.get(TravelerIdentity, tid) if tid is not None else None


def _self_identity(session: Session) -> TravelerIdentity | None:
    return (session.query(TravelerIdentity)
            .filter(TravelerIdentity.kind == "self")
            .order_by(TravelerIdentity.id).first())


def _auto_link_self(session: Session, trip_id: str) -> None:
    """Link the `self` traveller to a trip on creation (§11.2). No-op when there
    is no self identity yet, or the link already exists. Only with auth off,
    where nobody is signed in to be `by`: a `self` traveller with an account is
    asked like anyone (D-289), one without counts anyway."""
    ident = _self_identity(session)
    if ident is not None:
        who.add_to_roster(session, trip_id, ident)


def _link_creator(session: Session, trip_id: str, user) -> None:
    """Put a new trip's creator on its roster (§11.2: you're on your own trip).
    Their own traveller, never the deployment's `self` one: being on the roster
    makes a linked account an editor (D-199), so linking `self` handed the
    deployment owner every user's hand-made trips (YONDER-404). Auth off there's
    one user, who is the `self` traveller. A user with no traveller yet goes on
    no roster; they own the trip anyway (D-121)."""
    if user is None:
        if scope.unrestricted(user):
            _auto_link_self(session, trip_id)
        return
    ident = (session.get(TravelerIdentity, user.traveler_id)
             if user.traveler_id is not None else None)
    if ident is not None:
        who.add_to_roster(session, trip_id, ident, by=user)


def _waiting_for_owner(session: Session, trip_id: str, user, waiting: set[int]) -> list[dict]:
    """The accounts that wait for whoever decides who sees this trip (SPEC-16 §6).
    Nobody else learns that the person has one."""
    from app.models import User
    if not waiting or not scope.can_share_trip(user, session.get(Trip, trip_id)):
        return []
    return [{"id": t.id, "name": t.display_name, "user_id": u.id, "username": u.username}
            for u, t in session.query(User, TravelerIdentity)
            .join(TravelerIdentity, TravelerIdentity.id == User.traveler_id)
            .filter(TravelerIdentity.id.in_(waiting), scope.usable_account())
            .order_by(TravelerIdentity.display_name).all()]


def _travelers_context(session: Session, trip_id: str, user=None) -> dict:
    rows = (session.query(TripTraveler)
            .filter(TripTraveler.trip_id == trip_id).all())
    roles = {r.traveler_id: r.role for r in rows}
    idents = ({t.id: t for t in session.query(TravelerIdentity)
               .filter(TravelerIdentity.id.in_(roles)).all()} if roles else {})
    # self first, then companions alphabetically. Orphan rows (identity deleted)
    # are skipped silently.
    # Someone whose account the trip's owner hasn't agreed to is still a name to
    # everyone else on it (SPEC-16 §6); the owner is asked.
    waiting = {r.traveler_id for r in rows if r.awaiting_owner}
    with_login = who.with_login(session, roles, trip_id)
    left = (who.left_behind(session, list(idents.values()), "details")
            | who.closed(session, trip_id, idents))
    travelers = [_traveler_view(idents[tid], role, tid in with_login, tid in left)
                 for tid, role in roles.items() if tid in idents]
    travelers.sort(key=lambda v: (v["role"] != "self", v["name"].lower()))
    # "Add someone you've saved…" offers only your own people (D-265).
    avail_q = session.query(TravelerIdentity).filter(scope.traveler_filter(session, user))
    if roles:
        avail_q = avail_q.filter(~TravelerIdentity.id.in_(roles))
    home = scope.household_travellers(session, user)           # first (SPEC-16 §4)
    available = sorted(avail_q.order_by(TravelerIdentity.display_name).all(),
                       key=lambda t: t.id not in home)
    from app.trips import trip_preferences
    trip = session.get(Trip, trip_id)
    return {
        "trip_id": trip_id,
        # D-289: names for the trip's editors, and the viewer's own answer.
        "prefs_left_out": trip_preferences.left_out_names(session, trip, user),
        "prefs_note": (trip_preferences.ASK_EVERYONE_LINE
                       if scope.can_edit_trip(session, user, trip) else None),
        "my_prefs": who.my_answer(session, trip_id, _traveler_of(session, user)),
        "travelers": travelers,
        "travelers_waiting": _waiting_for_owner(session, trip_id, user, waiting),
        "travelers_available": [{"id": t.id, "name": t.display_name, "household": t.id in home}
                                for t in available],
        "travelers_manage_url": "/admin/traveler-identity/list",
    }


def _al_clients(session: Session, user):
    """The acting person's own integration clients (SPEC-8 D-150) — the trip
    page's AdventureLog push / sync / pull use their connection, never a
    server-wide one."""
    from app import integrations
    return integrations.clients_for_user(session, getattr(user, "id", None))


def _adventurelog(session: Session, request: Request):
    """The acting person's AdventureLog client, or None when they haven't
    connected AdventureLog (Settings → Connections)."""
    return _al_clients(session, scope.user_of(request)).adventurelog


def _photon():
    from app import demo
    if demo.enabled():
        # D-198: a demo server places its sample trips from the seed's own
        # table; it never reaches a geocoder.
        from app.demo_seed import SeedGeocoder
        return SeedGeocoder()
    from resolve.geocode import PhotonGeocoder
    return PhotonGeocoder(settings.photon_url)


class _NoGeocoder:
    """Looks nothing up: airports still come from Run·dere's own table."""

    def geocode_place(self, place):
        return None

    def geocode_freeform(self, text):
        return None


def geocoder_for(trip: Trip):
    """What places this trip's text. Never a geocoder for a linked trip: another
    server's words are sent nowhere (SPEC-14 §7)."""
    return _NoGeocoder() if scope.is_linked(trip) else _photon()


def _airport_resolver():
    """A `(code) -> Airport | None` lookup for location derivation
    (discover/places.py): Run·dere's own airport table (D-147), which needs no
    integration and covers every IATA airport. An unknown code drops and
    geocoding carries the rest."""
    from resolve import airports as airports_mod
    return airports_mod.lookup


def _collection_url(collection_id: str | None, base: str | None) -> str | None:
    """Browser-facing link to a collection on the viewer's AdventureLog (their
    connection's browser address), or None when either isn't there."""
    base = (base or "").rstrip("/")
    if not (base and collection_id):
        return None
    return f"{base}/collections/{collection_id}"


def _push_state(trip: Trip, clients) -> dict:
    """What the detail header shows for AdventureLog: a link if already pushed,
    a Push button if the viewer has an AdventureLog connection (D-146: the whole
    menu stays hidden for everyone else), or a disabled button + reason."""
    linked = bool(trip.adventurelog_collection_id)
    configured = clients.adventurelog is not None
    has_dates = bool(trip.start_date and trip.end_date)
    reason = ""
    if not linked:
        if not configured:
            reason = _NOT_CONNECTED
        elif not has_dates:
            reason = "Add a start and end date first — AdventureLog needs both."
    return {
        "al_linked": linked,
        "al_connected": configured,
        "al_show_push": configured and not linked,
        "al_can_push": configured and not linked and has_dates,
        "al_push_reason": reason,
    }


def trip_activities(session: Session, trip_id: str):
    return session.query(TripActivity).filter(
        TripActivity.trip_id == trip_id).all()


def _redirect(url: str) -> HTMLResponse:
    """HTMX client-side navigation — the post's answer is 'go here now'."""
    resp = HTMLResponse("")
    resp.headers["HX-Redirect"] = url
    return resp


def _refresh() -> HTMLResponse:
    """Reload the page the action came from, keeping its #section (4.5: a
    Discover action returns to the same section and city — a redirect that only
    changed the #fragment wouldn't reload at all)."""
    resp = HTMLResponse("")
    resp.headers["HX-Refresh"] = "true"
    return resp


def _to_sharing(trip_id: str) -> RedirectResponse:
    """Back to the Sharing tab. Its forms are plain posts, so an HX-Redirect
    header would leave the browser on a blank page."""
    return RedirectResponse(f"/trips/{trip_id}#sharing", status_code=303)


# ------------------------------------------------- trips others ask to share (D-285)
@router.post("/share-requests/{request_id}/accept", response_class=HTMLResponse)
def accept_share_request(request_id: str, request: Request,
                         session: Session = Depends(get_session)):
    from app import trip_sharing
    me = scope.user_of(request)
    trip_id = trip_sharing.accept(session, me, request_id) if me is not None else None
    # Taken back or run out meanwhile: Trips simply no longer lists it.
    return RedirectResponse(f"/trips/{trip_id}" if trip_id else "/trips", status_code=303)


@router.post("/share-requests/{request_id}/decline", response_class=HTMLResponse)
def decline_share_request(request_id: str, request: Request,
                          session: Session = Depends(get_session)):
    from app import trip_sharing
    me = scope.user_of(request)
    if me is not None:
        trip_sharing.decline(session, me, request_id)
    return RedirectResponse("/trips", status_code=303)


# ----------------------------------------------------------------- list / detail

@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
def index(request: Request, q: str = "", status: str = "upcoming", support: bool = False,
          managed: bool = False, session: Session = Depends(get_session)):
    from app import linked_trips
    ctx = {"request": request,
           # D-276: accounts only, like every page that takes in a file of data.
           "can_import": getattr(scope.user_of(request), "id", None) is not None,
           "share_requests": share_requests(session, scope.user_of(request)),
           "linked_notices": linked_trips.notices(session, scope.user_of(request)),
           "can_join": linked_trips.joining(),
           **_list_context(session, q, status, scope.user_of(request), support, managed)}
    return templates.TemplateResponse(request, "list.html", ctx)


@router.get("/list", response_class=HTMLResponse)
def list_partial(request: Request, q: str = "", status: str = "upcoming",
                 support: bool = False, managed: bool = False,
                 session: Session = Depends(get_session)):
    """Tabs + groups fragment for the live search, the Upcoming/Past tabs and
    an admin's support toggle (D-267), or a household manager's (D-286)."""
    ctx = {"request": request,
           **_list_context(session, q, status, scope.user_of(request), support, managed)}
    return templates.TemplateResponse(request, "_groups.html", ctx)


@router.get("/close", response_class=HTMLResponse)
def close_modal():
    """Clear the modal slot (HTMX has no built-in 'remove', so swap empty)."""
    return HTMLResponse("")


def _show_al_field(session: Session, request: Request) -> bool:
    """The trip form's AdventureLog collection field is for people who connected
    AdventureLog (D-146: an optional extra, never asked of anyone else)."""
    return _adventurelog(session, request) is not None


@router.get("/new", response_class=HTMLResponse)
def new_trip(request: Request, next: str = "/trips",
             session: Session = Depends(get_session)):
    return templates.TemplateResponse(request, "_trip_modal.html", {
        "request": request, "mode": "create", "title": "New trip",
        "action": "/trips", "next": next, "show_al": _show_al_field(session, request),
        "form": {"name": "", "start": "", "end": "", "notes": "",
                 "collection_id": ""}, "error": None})


@router.get("/{trip_id}", response_class=HTMLResponse)
def detail(trip_id: str, request: Request,
           session: Session = Depends(get_session)):
    trip = scope.trip_or_none(session, request, trip_id)
    if trip is None:
        return HTMLResponse("<p class='bp-empty'>That trip no longer exists.</p>",
                            status_code=404)
    ctx = {"request": request, **_detail_context(session, trip, scope.user_of(request))}
    return templates.TemplateResponse(request, "detail.html", ctx)


@router.get("/{trip_id}/map.json")
def trip_map_data(trip_id: str, request: Request, session: Session = Depends(get_session)):
    """The Map tab's data (SPEC-8 §17, D-256): the same builder as
    GET /api/v1/trips/{id}/map, with the same view rule as the trip page."""
    from fastapi.responses import JSONResponse

    from app.trips import trip_map
    trip = scope.trip_or_none(session, request, trip_id)
    if trip is None:
        return JSONResponse({"detail": "Not found"}, status_code=404)
    return JSONResponse(trip_map.trip_map(session, trip, scope.user_of(request)),
                        headers={"Cache-Control": "private, no-store"})


@router.post("/settings/map-filters")
def save_map_filters(request: Request, hidden: list[str] = Form(default=[]),
                     session: Session = Depends(get_session)):
    """The Map tab's toggles, saved on your own account (D-256) so every trip,
    device and app opens the same way. Unknown kinds are dropped. With sign-in
    off there is nobody to save for: 204, and the page keeps it in the browser."""
    from fastapi.responses import Response

    from app.models import User
    from app.trips import trip_map
    user = scope.user_of(request)
    if user is None or getattr(user, "id", None) is None:
        return Response(status_code=204)
    me = session.get(User, user.id)
    if me is None:
        return Response(status_code=204)
    me.trip_map_hidden = trip_map.clean_hidden(hidden) or None
    session.commit()
    return Response(status_code=204)


@router.get("/{trip_id}/timeline.pdf")
def timeline_pdf(trip_id: str, request: Request, download: bool = False,
                 session: Session = Depends(get_session)):
    """The Timeline tab as a shareable PDF itinerary (same visibility rules as
    the trip page)."""
    trip = scope.trip_or_none(session, request, trip_id)
    if trip is None:
        return HTMLResponse("<p class='bp-empty'>That trip no longer exists.</p>",
                            status_code=404)
    from app.trips import pdf
    try:
        return pdf.pdf_response(session, trip, download=download,
                                sections=pdf.sections_from_query(request.query_params),
                                user=scope.user_of(request))
    except pdf.Busy:
        return HTMLResponse(f"<p class='bp-empty'>{pdf.BUSY}</p>", status_code=503,
                            headers={"Retry-After": str(pdf.RETRY_SECONDS)})


@router.post("/{trip_id}/share", response_class=HTMLResponse)
def share_trip(trip_id: str, request: Request, user_id: str = Form(""),
               session: Session = Depends(get_session)):
    """Share this trip with another user (owner/admin only). Member = full access."""
    trip = scope.trip_or_none(session, request, trip_id)
    me = scope.user_of(request)
    if trip is None or me is None:
        return HTMLResponse("", status_code=404)
    if not scope.can_share_trip(me, trip):
        return HTMLResponse("<p>Only the trip owner can share it.</p>", status_code=403)
    # Someone the owner isn't offered changes nothing, whether or not the id is
    # an account's (D-285).
    from app import trip_sharing
    trip_sharing.share(session, me, trip, user_id)
    return _to_sharing(trip.id)


@router.post("/{trip_id}/share-request", response_class=HTMLResponse)
def request_share(trip_id: str, request: Request, who_typed: str = Form("", alias="who"),
                  session: Session = Depends(get_session)):
    """Ask someone the owner doesn't know here, by exact username or email
    (D-285). The page looks the same whether or not they have an account."""
    trip = scope.trip_or_none(session, request, trip_id)
    me = scope.user_of(request)
    if trip is None or me is None:
        return HTMLResponse("", status_code=404)
    if not scope.can_share_trip(me, trip):
        return HTMLResponse("<p>Only the trip owner can share it.</p>", status_code=403)
    from app import trip_sharing
    try:
        trip_sharing.request(session, me, trip, who_typed)
    except trip_sharing.Refused as e:
        return HTMLResponse(f"<p>{escape(str(e))}</p>"
                            f"<p><a href='/trips/{trip.id}#sharing'>Back to the trip</a></p>",
                            status_code=400)
    return _to_sharing(trip.id)


@router.post("/{trip_id}/share-request/cancel", response_class=HTMLResponse)
def cancel_share_request(trip_id: str, request: Request, request_id: str = Form(""),
                         session: Session = Depends(get_session)):
    trip = scope.trip_or_none(session, request, trip_id)
    me = scope.user_of(request)
    if trip is None or me is None:
        return HTMLResponse("", status_code=404)
    if not scope.can_share_trip(me, trip):
        return HTMLResponse("<p>Only the trip owner can change sharing.</p>", status_code=403)
    from app import trip_sharing
    trip_sharing.cancel(session, trip, request_id)
    return _to_sharing(trip.id)


@router.post("/{trip_id}/owner", response_class=HTMLResponse)
def assign_owner(trip_id: str, request: Request, user_id: str = Form(""),
                 session: Session = Depends(get_session)):
    """Give an ownerless trip an owner (admin only, YONDER-165). Only for trips
    with NO owner — changing an existing owner isn't offered."""
    trip = scope.trip_or_none(session, request, trip_id)
    me = scope.user_of(request)
    if trip is None or me is None:
        return HTMLResponse("", status_code=404)
    if not me.is_admin:
        return HTMLResponse("<p>Only an admin can assign a trip's owner.</p>", status_code=403)
    from app import trip_links, trip_sharing
    if trip_links.lock(session, trip.id):
        session.refresh(trip)            # another admin may have been first
    if trip.owner_id is not None:
        return HTMLResponse("<p>This trip already has an owner.</p>", status_code=409)
    from app.models import User
    target = session.get(User, user_id) if user_id else None
    if target is None or not target.is_active:
        return HTMLResponse("<p>Pick an active user.</p>", status_code=400)
    trip.owner_id = target.id
    trip_sharing.drop_for_trip(session, trip.id)
    trip_links.owner_changed(session, trip.id)
    who.owner_given(session, target.id)
    session.commit()
    log.info("trip %s assigned to owner %s by admin %s", trip.id, target.username, me.username)
    return _to_sharing(trip.id)


@router.post("/{trip_id}/unshare", response_class=HTMLResponse)
def unshare_trip(trip_id: str, request: Request, user_id: str = Form(""),
                 session: Session = Depends(get_session)):
    trip = scope.trip_or_none(session, request, trip_id)
    me = scope.user_of(request)
    if trip is None or me is None:
        return HTMLResponse("", status_code=404)
    if not scope.can_share_trip(me, trip):
        return HTMLResponse("<p>Only the trip owner can change sharing.</p>", status_code=403)
    from app.models import TripMember
    session.query(TripMember).filter_by(trip_id=trip.id, user_id=user_id).delete()
    session.commit()
    return _to_sharing(trip.id)


@router.post("/{trip_id}/unshare-household", response_class=HTMLResponse)
def unshare_household(trip_id: str, request: Request, session: Session = Depends(get_session)):
    """Take this trip back from the household, for good (D-300). Shares made by hand stay."""
    trip = scope.trip_or_none(session, request, trip_id)
    me = scope.user_of(request)
    if trip is None or me is None:
        return HTMLResponse("", status_code=404)
    if not scope.can_share_trip(me, trip):
        return HTMLResponse("<p>Only the trip owner can change sharing.</p>", status_code=403)
    from app import household_sharing
    household_sharing.off_for_trip(session, trip)
    return _to_sharing(trip.id)


@router.get("/{trip_id}/derived-locations", response_class=HTMLResponse)
def derived_locations(trip_id: str, request: Request,
                      session: Session = Depends(get_session)):
    """The Refine places sheet (D-68; "What Yonder found", then Refine Discovery,
    YONDER-264): show the destination set Discovery
    DERIVED from this trip's own activities (D-62) — with per-place provenance
    and the places that couldn't be verified — so the operator sees the
    pipeline's starting point rather than guessing at it. On-demand modal, read
    from the same discover.places output a run would use, so it doubles as a
    pre-flight check."""
    trip = scope.trip_or_none(session, request, trip_id, own=True)
    if trip is None:
        return HTMLResponse("", status_code=404)
    return templates.TemplateResponse(request, "_derived_locations.html",
                                      _derived_locations_ctx(request, session, trip))


@router.post("/{trip_id}/derived-locations/mine", response_class=HTMLResponse)
def choose_places(trip_id: str, request: Request, place: str = Form(""),
                  suggestion: str = Form(""), remove: str = Form(""), start: str = Form(""),
                  end: str = Form(""), what: str = Form("add"),
                  session: Session = Depends(get_session)):
    """On a trip on another server: where the person is going, and which dates a model may
    be told (D-297). Theirs to say: an assistant has read the host's words."""
    from app import linked_places
    trip = scope.trip_or_none(session, request, trip_id, own=True)
    if trip is None or not scope.is_linked(trip):
        return HTMLResponse("", status_code=404)
    authn.refuse_connected_apps(request)
    if not authn.by_own_hand(request):
        raise HTTPException(status_code=403, detail="choose places yourself, on the web")
    said = None
    try:
        if what == "remove":
            linked_places.remove(session, trip, remove)
        elif what == "dates":
            linked_places.set_dates(session, trip, start, end)
        else:
            linked_places.add(session, trip, _photon(), typed=place, key=suggestion)
    except linked_places.NotFound as why:
        session.rollback()
        said = str(why)
    sheet = templates.TemplateResponse(request, "_derived_locations.html", {
        **_derived_locations_ctx(request, session, trip), "said": said, "typed": place})
    # The tab behind it offers a run once there is a place.
    behind = templates.env.get_template("_discovery_section.html").render(
        request=request, trip={"id": trip.id}, oob=True,
        **_discovery_context(session, trip.id, _viewer_uid(request)))
    return HTMLResponse(sheet.body.decode() + behind)


def _excluded_keys(session: Session, trip_id: str, uid: str | None) -> set[str]:
    """Places this person chose not to research on this trip (per person, 4.1)."""
    return {e.place_key for e in session.query(DiscoveryExclusion)
            .filter(DiscoveryExclusion.trip_id == trip_id,
                    DiscoveryExclusion.user_id == uid).all()}


def discovery_places(session: Session, trip: Trip, uid: str | None) -> dict:
    """The places Discovery will research on this trip for one person (D-62/D-68):
    derived from the trip's own activities, each with where it came from, whether
    it's home or in the home country (skipped or narrowed), and whether this person
    excluded it (4.1: per person). Shared by the web sheet, /api/v1 and MCP
    (YONDER-264)."""
    from app.resolving import load_homes_for_user
    from discover.home_filter import home_country_set, is_home_place
    from discover.places import derive_locations
    # D-252: Discover researches the plan, not what's only proposed.
    acts = proposals.counting(trip_activities(session, trip.id))
    from app import linked_places            # on a linked trip, the person's own (D-297)
    result = linked_places.derived(session, trip) or derive_locations(
        acts, resolve_airport=_airport_resolver(), geocoder=geocoder_for(trip))
    profiles = load_homes_for_user(session, uid)
    hc = home_country_set(result.places, profiles, trip.start_date)
    excluded = _excluded_keys(session, trip.id, uid)
    places = [{
        "label": p.label, "city": p.city, "country": p.country,
        "lat": p.lat, "lon": p.lon, "key": p.place_key,
        "sources": [f"{pr['activity_type']} · {pr['field']}"
                    for pr in p.provenance],
        "is_home": is_home_place(p, profiles, trip.start_date),
        "home_country": bool(p.country and p.country.upper() in hc),
        "excluded": p.place_key in excluded,
    } for p in result.places]
    return {"places": places, "countries": result.countries, "dropped": result.dropped}


def set_place_excluded(session: Session, trip_id: str, uid: str | None, place_key: str,
                       excluded: bool) -> None:
    """Exclude (or include again) one place from this person's Discovery on a trip.
    Idempotent. Excluding also drops that place's DRAFT findings for instant
    feedback; country-scope findings reconcile on the next run (the runner prunes
    stale drafts)."""
    existing = (session.query(DiscoveryExclusion)
                .filter(DiscoveryExclusion.trip_id == trip_id,
                        DiscoveryExclusion.user_id == uid,
                        DiscoveryExclusion.place_key == place_key).first())
    if not excluded:
        if existing is not None:
            session.delete(existing)
        session.commit()
        return
    if existing is None:
        session.add(DiscoveryExclusion(trip_id=trip_id, user_id=uid, place_key=place_key))
    for f in (session.query(DiscoveryFinding)
              .filter(DiscoveryFinding.trip_id == trip_id,
                      DiscoveryFinding.user_id == uid,
                      DiscoveryFinding.place_key == place_key,
                      DiscoveryFinding.status == "draft").all()):
        from discover import items as discovery_items
        discovery_items.delete_for_finding(session, f.id)
        session.delete(f)
    session.commit()


def _derived_locations_ctx(request: Request, session: Session, trip: Trip) -> dict:
    # Discover is per person (4.1): the viewer's homes and exclusions.
    found = discovery_places(session, trip, _viewer_uid(request))
    chosen = None
    if scope.is_linked(trip):
        from app import linked_places
        start, end = linked_places.dates(session, trip)
        chosen = {"offered": linked_places.offered(session, trip), "start": start, "end": end,
                  "trip_start": trip.start_date or "", "trip_end": trip.end_date or ""}
    return {
        "chosen": chosen,
        "request": request, "trip_id": trip.id, "trip_name": trip.name, **found,
        "has_home": any(p["is_home"] or p["home_country"] for p in found["places"]),
    }


@router.post("/{trip_id}/derived-locations/toggle", response_class=HTMLResponse)
def toggle_excluded_place(trip_id: str, place_key: str = Form(""),
                          request: Request = None,
                          session: Session = Depends(get_session)):
    """Exclude/include a derived place, then re-render the viewer. Excluding also
    drops that place's DRAFT findings for instant feedback; country-scope findings
    reconcile on the next run (the runner prunes stale drafts)."""
    trip = scope.trip_or_none(session, request, trip_id, own=True)
    if trip is None or not place_key:
        return HTMLResponse("", status_code=404)
    uid = _viewer_uid(request)
    now_excluded = place_key in _excluded_keys(session, trip_id, uid)
    set_place_excluded(session, trip_id, uid, place_key, not now_excluded)
    return templates.TemplateResponse(request, "_derived_locations.html",
                                      _derived_locations_ctx(request, session, trip))


# --------------------------------------------------------------- discovery (3.0)

TOPIC_ORDER = ["weather", "currency", "plugs", "visa", "safety", "events",
               "food", "language", "language_regional", "language_local", "packing",
               "research"]
TOPIC_LABELS = {
    "weather": "Weather", "currency": "Currency", "plugs": "Plugs & voltage",
    "visa": "Visa & vaccination", "safety": "Safety & transport",
    "events": "Events & activities", "food": "Food & drink", "language": "Language",
    "language_regional": "Regional language", "language_local": "Local phrases & register",
    "packing": "Packing",
    # YONDER-108: research saved by an AI agent over MCP/API (`save_research`,
    # POST /api/v1/trips/{id}/findings) — the caller's own, reviewed like any finding.
    "research": "Research (AI agents)",
}
def _iso_or_none(value: str | None) -> str | None:
    """The ISO 4217 code, or None for anything no currency picker would offer."""
    from app.expenses import currency_code
    try:
        return currency_code(value)
    except ValueError:
        return None


_MD_BOLD = re.compile(r"\*\*(.+?)\*\*")
_MD_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^\s)]+)\)")


def _bold_label(body_md: str | None) -> str:
    """The leading **bold** place label a finding body opens with (e.g.
    "Geneva, CH"), used to re-title a regenerated language finding."""
    m = _MD_BOLD.match((body_md or "").lstrip())
    return m.group(1) if m else ""


def _render_md(text: str | None) -> Markup:
    """Minimal, safe render of a finding's body: escape first, then a tiny
    subset — **bold**, "### " headings, "> " callouts, "- " bullets, line
    breaks. No markdown dependency; the raw markdown is what later crosses to an
    AdventureLog Note (the LLM resolvers lean on headings/callouts, so the
    renderer grew to match them)."""
    if not text:
        return Markup("")
    # Stash [text](http…url) links before escaping so their href survives intact,
    # then re-insert them as safe anchors at the end (href + text escaped).
    links: list[tuple[str, str]] = []

    def _stash(m):
        links.append((m.group(1), m.group(2)))
        return f"\x00L{len(links) - 1}\x00"

    html = str(escape(_MD_LINK.sub(_stash, text)))
    html = _MD_BOLD.sub(r"<strong>\1</strong>", html)
    out = []
    for line in html.split("\n"):
        stripped = line.lstrip()
        quote = stripped.startswith("&gt;")          # '>' escaped to '&gt;'
        if quote:
            stripped = stripped[4:].lstrip()
        if stripped.startswith("### "):
            content = f'<span class="yn-fh">{stripped[4:]}</span>'
        elif stripped.startswith("- "):
            content = "• " + stripped[2:]
        elif quote:
            content = stripped
        else:
            content = line
        if quote:
            content = f'<span class="yn-fq">{content}</span>'
        out.append(content)
    joined = "<br>".join(out)
    for i, (label, url) in enumerate(links):
        anchor = (f'<a href="{escape(url)}" target="_blank" rel="noopener">'
                  f'{escape(label)}</a>')
        joined = joined.replace(f"\x00L{i}\x00", anchor)
    return Markup(joined)


def _finding_view(f: DiscoveryFinding, ended: bool = False) -> dict:
    from discover import attribution as _attribution
    from discover import policy as _policy
    data = f.data or {}
    return {
        "id": f.id, "topic": f.topic, "place_key": f.place_key,
        "scope": f.scope, "status": f.status, "confidence": f.confidence,
        "body": _render_md(f.body_md), "sources": f.sources or [],
        # The data licence's required credit (Open-Meteo, CC BY 4.0), shown
        # once per section by _discovery_section.html — not tucked in Sources.
        "attribution": _attribution.for_finding(f.resolver),
        "is_currency": f.topic == "currency",
        # 4.5 Food/Events: the city write-up shown above the tables.
        "summary": _render_md(data.get("summary")) if data.get("summary") else None,
        "dishes": [d for d in (data.get("local_dishes") or []) if isinstance(d, str)],
        "warnings": [w for w in (data.get("allergy_warnings") or []) if isinstance(w, str)],
        "currency": data.get("currency") or "",
        "rates_date": data.get("date") or "",
        "parts": _safety_parts(data) if f.topic == "safety" else None,
        "is_language": f.topic == "language",
        # Language findings aren't per-finding re-runnable: national detection is
        # a pure function of country (re-run can only clobber a manual Languages
        # pick), and the regional/local overlays key on the trip's places. The
        # Languages picker is the tool for those; other topics keep Re-run.
        # Saved research (YONDER-108) has no resolver to re-run either.
        # A past trip runs nothing (D-157), so no finding offers a re-run either.
        "rerunnable": (not f.topic.startswith("language") and f.topic != "research"
                       and not ended),
        "ended": ended,
        "has_rates": bool(data.get("rates")),
        "lockable": _policy.is_lockable(f.topic),
        "locked": _policy.is_locked(f),
        "external": _policy.is_external(f),
        "agent": _policy.agent_label(f),
        # Superseded versions of saved research (YONDER-108), newest first.
        "history": [{"when": (h.get("generated_at") or "")[:10], "status": h.get("status"),
                     "agent": h.get("agent"),
                     "body": _render_md(h.get("body_md")), "sources": h.get("sources") or []}
                    for h in (data.get("history") or []) if isinstance(h, dict)],
    }


_KIND_LABELS = {
    "restaurant": "Restaurants", "cafe": "Cafés", "bar": "Bars", "pub": "Pubs",
    "brewery": "Breweries", "distillery": "Distilleries", "winery": "Wineries",
    "market": "Markets", "bakery": "Bakeries", "dessert": "Desserts",
    "street_food": "Street food",
}


def _when_label(i) -> str:
    """"Oct 14" / "Oct 14 – 16" / the source's own wording."""
    def fmt(v):
        try:
            d = datetime.strptime(v[:10], "%Y-%m-%d")
        except (TypeError, ValueError):
            return None
        out = d.strftime("%b %-d")
        return out + (f", {v[11:16]}" if len(v) > 10 else "")
    start, end = fmt(i.starts_on), fmt(i.ends_on)
    if start and end and end != start:
        return f"{start} – {end}"
    return start or (i.when_text or "")


def _item_view(i, on_timeline: dict) -> dict:
    from discover import items as disc_items
    src = next((s.get("url") for s in (i.sources or []) if s.get("url")), None)
    act = on_timeline.get(i.activity_id) if i.activity_id else None
    extra = i.extra or {}
    return {
        "id": i.id, "name": i.name, "kind": i.kind,
        "kind_label": _KIND_LABELS.get(i.kind, i.kind.replace("_", " ").title()),
        "neighbourhood": i.neighbourhood, "address": i.address,
        "what_to_get": i.what_to_get,
        "price": "$" * min(max(i.price_tier or 0, 0), 4),        # never a page of them
        "when": _when_label(i), "sort_when": i.starts_on or "9999",
        "venue": i.venue, "details": i.details, "duration": i.duration,
        "booking": i.booking, "website": i.website, "source_url": src,
        "map_url": disc_items.map_url(i), "hidden": bool(i.hidden),
        "hidden_reason": (i.hidden_reason or disc_items.DEFAULT_HIDE_REASON) if i.hidden else None,
        "heads_up": bool(extra.get("heads_up")), "local_specialty": bool(extra.get("local_specialty")),
        "agent": i.agent if i.origin == "agent" else None,
        "on_timeline": act,   # {"when": "Oct 14"} or None
    }


def _item_cities(session: Session, trip_id: str, uid: str | None,
                 views: dict[str, list]) -> dict[str, list]:
    """Food & Drink / Events & Activities as cities (4.5): each city's finding
    (summary, status) plus its items grouped into tables. Keyed by section."""
    from app.models import DiscoveryItem
    rows = (session.query(DiscoveryItem)
            .filter(DiscoveryItem.trip_id == trip_id, DiscoveryItem.user_id == uid)
            .order_by(DiscoveryItem.name).all())
    act_ids = [r.activity_id for r in rows if r.activity_id]
    on_tl = {}
    for a in (session.query(TripActivity).filter(TripActivity.id.in_(act_ids)).all()
              if act_ids else []):
        on_tl[a.id] = {"when": _when_label(SimpleNamespace(starts_on=a.starts_at or None,
                                                           ends_on=None, when_text=""))}
    by_finding: dict[str, list] = {}
    for r in rows:
        by_finding.setdefault(r.finding_id, []).append(_item_view(r, on_tl))
    out: dict[str, list] = {}
    for topic in ("food", "events"):
        cities = []
        for f in views.get(topic, []):
            its = by_finding.get(f["id"], [])
            shown = [i for i in its if not i["hidden"]]
            if topic == "food":
                order = list(_KIND_LABELS)
                groups = [{"label": _KIND_LABELS[k], "kind": k,
                           "rows": [i for i in its if i["kind"] == k]} for k in order]
                groups += [{"label": "Other", "kind": "other",
                            "rows": [i for i in its if i["kind"] not in _KIND_LABELS]}]
            else:
                dated = sorted([i for i in its if i["kind"] == "event" and not i["heads_up"]],
                               key=lambda i: i["sort_when"])
                groups = [
                    {"label": "Heads-up while you're there", "kind": "heads_up",
                     "rows": [i for i in its if i["heads_up"]]},
                    {"label": "Events", "kind": "event", "rows": dated},
                    {"label": "Activities", "kind": "activity",
                     "rows": [i for i in its if i["kind"] == "activity"]},
                ]
            groups = [g for g in groups if g["rows"]]
            srcs, seen = [], set()
            for s in (f["sources"] or []) + [{"url": i["source_url"], "title": i["name"]}
                                             for i in its if i["source_url"]]:
                u = (s or {}).get("url")
                if u and u not in seen:
                    seen.add(u)
                    srcs.append({"url": u, "title": s.get("title") or u,
                                 "domain": urlparse(u).netloc.removeprefix("www.")})
            srcs.sort(key=lambda s: s["domain"])
            cities.append({"finding": f, "key": f["place_key"],
                           "label": f["place_key"].split(":", 1)[-1],
                           "groups": groups, "count": len(shown),
                           "hidden": len(its) - len(shown), "sources": srcs})
        out[topic] = cities
    return out


def _safety_parts(data: dict) -> dict | None:
    """Safety & Transport as headed subsections (4.5, YONDER-168) from the
    structured data the local resolver stores. None for a finding without it
    (e.g. an agent's markdown) — that one renders its text as before."""
    safety = data.get("safety") if isinstance(data.get("safety"), dict) else None
    transport = data.get("transport") if isinstance(data.get("transport"), dict) else None
    if not (safety or transport):
        return None

    def strs(xs):
        return [x.strip() for x in (xs or []) if isinstance(x, str) and x.strip()]

    out = {"safety": [], "transport": [], "single_source": False}
    if safety:
        if (safety.get("summary") or "").strip():
            out["safety"].append({"h": "Summary", "text": safety["summary"].strip()})
        adv = [{"text": a.get("text", "").strip(), "url": a.get("source_url")}
               for a in (safety.get("advisories") or [])
               if isinstance(a, dict) and (a.get("text") or "").strip()]
        if adv:
            out["safety"].append({"h": "Advisories", "links": adv})
        if strs(safety.get("scams")):
            out["safety"].append({"h": "Scams to know", "list": strs(safety.get("scams"))})
        out["single_source"] = safety.get("corroborated") is False
    if transport:
        for key, h in (("summary", "Getting around"), ("public_transit", "Public transit"),
                       ("from_airport", "From the airport")):
            if isinstance(transport.get(key), str) and transport[key].strip():
                out["transport"].append({"h": h, "text": transport[key].strip()})
        for key, h in (("ride_hailing", "Ride-hailing that works here"),
                       ("apps", "Apps to install"), ("tips", "Tips")):
            if strs(transport.get(key)):
                out["transport"].append({"h": h, "list": strs(transport.get(key))})
    return out if (out["safety"] or out["transport"]) else None


def _run_view(run: DiscoveryRun) -> dict:
    return {"status": run.status, "phase": run.phase, "done": run.done,
            "total": run.total,
            "when": run.finished_at.strftime("%Y-%m-%d %H:%M")
            if run.finished_at else ""}


def _discovery_context(session: Session, trip_id: str, uid: str | None) -> dict:
    """The Discover tab for ONE person (4.1): their own findings and runs."""
    findings = (session.query(DiscoveryFinding)
                .filter(DiscoveryFinding.trip_id == trip_id,
                        DiscoveryFinding.user_id == uid).all())
    from discover import sections as disc_sections
    from discover.runner import trip_has_ended
    trip = session.get(Trip, trip_id)
    ended = trip_has_ended(trip)
    from app import linked_places
    chosen = linked_places.derived(session, trip)        # None on this server's own trips
    grouped: dict[str, list] = {}
    for f in findings:
        grouped.setdefault(f.topic, []).append(f)
    views: dict[str, list] = {}
    topic_groups = []
    for topic in TOPIC_ORDER:
        fs = grouped.get(topic)
        if fs:
            fs.sort(key=lambda x: x.place_key or "")
            views[topic] = [_finding_view(f, ended) for f in fs]
            topic_groups.append({"topic": topic,
                                 "label": TOPIC_LABELS.get(topic, topic),
                                 "findings": views[topic]})
    # 4.5: the currency calculator lives in the trip header (YONDER-166).
    currencies = [{"id": v["id"], "code": v["currency"], "place_key": v["place_key"]}
                  for v in views.get("currency", []) if v["has_rates"]]
    last = (session.query(DiscoveryRun)
            .filter(DiscoveryRun.trip_id == trip_id, DiscoveryRun.user_id == uid)
            .order_by(DiscoveryRun.started_at.desc()).first())
    running = last is not None and last.status == "running"
    run_progress = None
    if running:
        pct = int(100 * last.done / last.total) if last.total else 0
        run_progress = {"phase": last.phase or "starting", "done": last.done,
                        "total": last.total, "pct": pct}
    secs = disc_sections.build(views)
    cities = _item_cities(session, trip_id, uid, views)
    from discover.weather_summary import summarize as weather_summary
    weather = weather_summary([((f.place_key or "").split(":", 1)[-1], f.data)
                               for f in grouped.get("weather", [])])
    for s in secs:
        if s["key"] in cities:
            s["cities"] = cities[s["key"]]
        if s["key"] == "weather":
            s["summary"] = weather
    return {"discovery_topics": topic_groups,
            "discovery_sections": secs,
            "discovery_default_section": disc_sections.DEFAULT_SECTION,
            "trip_currencies": currencies,
            "discovery_has_findings": bool(findings),
            "discovery_ended": ended,
            "discovery_last": _run_view(last) if last else None,
            "discovery_running": running,
            "discovery_run": run_progress,
            # On a trip on another server (D-297): nothing goes from here onto its
            # timeline, and the person says first where they are going.
            "discovery_stays": chosen is not None,
            "discovery_needs_places": chosen is not None and not chosen.places,
            "hide_reasons": _hide_reasons()}


def _hide_reasons():
    from discover.items import HIDE_REASONS
    return HIDE_REASONS


def _resolvers():
    from discover.resolvers import build_deterministic
    return build_deterministic(
        frankfurter_url=settings.frankfurter_url,
        open_meteo_url=settings.open_meteo_url,
        open_meteo_archive_url=settings.open_meteo_archive_url)


def _llm_resolvers(user_id: str | None = None):
    from discover.resolvers import build_llm
    from app import ai
    return build_llm(searxng_url=settings.searxng_url, llm=ai.endpoint(ai.DISCOVER, user_id),
                     timeout=settings.llm_timeout_seconds)


def _discovery_section(request: Request, session: Session, trip: Trip) -> HTMLResponse:
    ctx = {"request": request, "trip": {"id": trip.id},
           **_discovery_context(session, trip.id, _viewer_uid(request))}
    return templates.TemplateResponse(request, "_discovery_section.html", ctx)


def _base_currencies(traveler) -> tuple[str, ...]:
    """Base currencies the currency resolver + calculator convert FROM (D-65),
    for ONE person (4.1 — Discover is per person):
      1. their EXPLICIT base currency from their travel profile
         (`who.details`, so never another account's, D-294) — not derived from nationality or home;
      2. then the deployment's ALWAYS-ON base currencies
         (TX_DISCOVERY_BASE_CURRENCIES), for reference (e.g. USD for Cuba).
    With no pick, just the deployment set."""
    codes: list[str] = []
    c = ((traveler.base_currency if traveler else None) or "").strip().upper()
    if c:
        codes.append(c)
    for c in settings.base_currency_list:          # always-on deployment extras
        if c not in codes:
            codes.append(c)
    return tuple(codes)


@router.post("/{trip_id}/discover", response_class=HTMLResponse)
def run_discovery_route(trip_id: str, request: Request,
                        session: Session = Depends(get_session)):
    """Launch a Discovery pass — BOTH tiers on a background worker (§6.1) — and
    return the self-polling section. The deterministic findings land in the first
    few seconds; the LLM findings stream in as each resolver finishes. A run is
    already in flight? Just show its panel (one run per person per trip).

    Per person (4.1): the run uses the VIEWER's discovery profile, nationality,
    base currency, homes and excluded places, and its findings are theirs; the
    profile carries the constraints of everyone who said yes, combined (D-251,
    D-289)."""
    trip = scope.trip_or_none(session, request, trip_id, own=True)
    if trip is None:
        return HTMLResponse("", status_code=404)
    start_discovery(session, trip, scope.user_of(request))   # ended: the section says why
    return _discovery_section(request, session, trip)


def discovery_topics() -> set[str]:
    """Every topic a run can refresh: the deterministic and LLM resolvers'."""
    return {r.topic for r in [*_resolvers(), *_llm_resolvers()]}


def start_discovery(session: Session, trip: Trip, user, *, topic: str | None = None,
                    place_key: str | None = None) -> bool:
    """Launch `user`'s Discovery run on a trip they can see — the ONE launch the
    web button and /api/v1 (YONDER-238) share. `user` None = auth off. False when
    the trip has ended (D-157: refused server-side, not just a hidden button);
    True otherwise, including when their run is already in flight (one run per
    person per trip — no second run is started). `topic`/`place_key` narrow it
    to a targeted refresh (discovery_jobs.launch); a whole-trip or targeted run
    respects locked, rejected and agent-written findings the same way."""
    from app.resolving import load_homes_for_user
    from app.trips import discovery_jobs as dj
    from datetime import date as _date
    from discover.runner import trip_has_ended
    from app.trips import trip_preferences as _trip_prefs
    if trip_has_ended(trip):
        return False
    uid = user.id if user else None
    if dj.running_run(session, trip.id, uid) is None:
        ident = _traveler_of(session, user)
        profile = _discovery_profile_row(session, ident, uid is None,
                                         account=uid or who.ANYONE)
        mine = who.details(ident, uid or who.ANYONE)                 # D-294
        dj.launch(trip.id, resolve_airport=_airport_resolver(), geocoder=_photon(),
                  det_resolvers=_resolvers(), llm_resolvers=_llm_resolvers(uid),
                  home_profiles=load_homes_for_user(session, uid),
                  excluded=_excluded_keys(session, trip.id, uid),
                  # D-251: an editor's run plans for everyone who said yes (D-289)
                  discovery_profile=_trip_prefs.discover_profile(
                      session, trip, user, profile.values if profile else None),
                  nationality=mine.nationality,
                  base_currencies=_base_currencies(mine),
                  today=_date.today().isoformat(), user_id=uid,
                  topic=topic, place_key=place_key)
    return True


@router.get("/{trip_id}/discover/status", response_class=HTMLResponse)
def discovery_status_route(trip_id: str, request: Request,
                           session: Session = Depends(get_session)):
    """Poll target for the running-run panel. Reading it also settles an orphaned
    run (restart → failed). When the run is no longer `running`, the returned
    section carries no poll trigger, so the panel stops on its own."""
    from app.trips import discovery_jobs as dj
    trip = scope.trip_or_none(session, request, trip_id, own=True)
    if trip is None:
        return HTMLResponse("", status_code=404)
    dj.running_run(session, trip_id, _viewer_uid(request))   # settle orphans
    return _discovery_section(request, session, trip)


def _finding_or_404(session: Session, request: Request, trip_id: str,
                    fid: str) -> DiscoveryFinding | None:
    """A finding on a trip the viewer can access, and only their OWN (4.1).
    Anything else reads as missing."""
    f = session.get(DiscoveryFinding, fid)
    if f is None or f.trip_id != trip_id or f.user_id != _viewer_uid(request):
        return None
    if scope.trip_or_none(session, request, trip_id, own=True) is None:
        return None
    return f


def _item_or_none(session: Session, request: Request, trip_id: str, item_id: str):
    """A Discover item on a trip the viewer can access, and only their OWN."""
    from app.models import DiscoveryItem
    if not item_id:
        return None
    i = session.get(DiscoveryItem, item_id)
    if i is None or i.trip_id != trip_id or i.user_id != _viewer_uid(request):
        return None
    if scope.trip_or_none(session, request, trip_id, own=True) is None:
        return None
    return i


@router.get("/{trip_id}/discovery-item/{item_id}/to-timeline", response_class=HTMLResponse)
def item_to_timeline_form(trip_id: str, item_id: str, request: Request,
                          session: Session = Depends(get_session)):
    """The activity form, filled in from a Discover item (4.5): Restaurant for
    food, Event on its date, Tour / activity otherwise. The person sets the time."""
    from discover import items as disc_items
    i = _item_or_none(session, request, trip_id, item_id)
    # Not from here onto another server's trip (SPEC-14 §6.2): Discover stays here.
    if i is None or scope.is_linked(session.get(Trip, trip_id)):
        return HTMLResponse("", status_code=404)
    atype, values = disc_items.activity_for(i)
    ctx = _activity_modal_ctx(request, trip_id, mode="create",
                              action=f"/trips/{trip_id}/activity", atype=atype,
                              values=values, session=session)
    ctx.update(title=f"Add to timeline — {i.name}", discovery_item_id=i.id)
    return templates.TemplateResponse(request, "_activity_modal.html", ctx)


@router.post("/{trip_id}/discovery-item/{item_id}/hide", response_class=HTMLResponse)
def item_hide(trip_id: str, item_id: str, request: Request, hidden: str = Form("1"),
              reason: str = Form(""), session: Session = Depends(get_session)):
    """Hide (or bring back) a Discover row. Hidden rows stay hidden when Discover
    or an agent refreshes the city. The reason defaults to "not my thing" (what
    agents read as a dislike); "closed" and "been there" say nothing about taste."""
    from discover import items as disc_items
    i = _item_or_none(session, request, trip_id, item_id)
    if i is None:
        return HTMLResponse("", status_code=404)
    if hidden == "1":
        disc_items.hide(i, reason or None)
    else:
        disc_items.unhide(i)
    session.commit()
    return _discovery_section(request, session, scope.trip_or_none(session, request, trip_id, own=True))


@router.post("/{trip_id}/finding/{fid}/rerun", response_class=HTMLResponse)
def rerun_finding_route(trip_id: str, fid: str, request: Request,
                        session: Session = Depends(get_session)):
    """Regenerate this one finding (the per-topic re-run). Re-fetches live topics
    (weather/currency) and overrides a manual edit — an explicit fresh copy."""
    from discover.runner import rerun_finding, trip_has_ended
    f = _finding_or_404(session, request, trip_id, fid)
    if f is None:
        return HTMLResponse("", status_code=404)
    if trip_has_ended(session.get(Trip, trip_id)):         # D-157; reload shows the reason
        return _refresh()
    # Language findings aren't re-runnable (see _finding_view) — never let a
    # stale/forged POST overwrite a manual Languages pick.
    if f.topic.startswith("language") or f.topic == "research":
        return _refresh()
    rerun_finding(session, f, resolve_airport=_airport_resolver(),
                  geocoder=_photon(), resolvers=_resolvers(),
                  base_currencies=_base_currencies(who.details(
                      _viewer_traveler(session, request), _viewer_uid(request) or who.ANYONE)))
    return _refresh()


@router.get("/{trip_id}/finding/{fid}/edit", response_class=HTMLResponse)
def edit_finding(trip_id: str, fid: str, request: Request,
                 session: Session = Depends(get_session)):
    f = _finding_or_404(session, request, trip_id, fid)
    if f is None:
        return HTMLResponse("", status_code=404)
    # Language uses a structured picker, not free text (you pick from the vetted
    # list) — every other topic edits as markdown.
    if f.topic == "language":
        from discover.resolvers.language import supported_languages
        from discover import langdata
        chosen = {l.get("code") for l in (f.data or {}).get("languages", [])}
        options = [{"code": c, "name": n, "checked": c in chosen}
                   for c, n in supported_languages(langdata.phrasebook(session))]
        return templates.TemplateResponse(request, "_language_edit.html", {
            "request": request, "trip_id": trip_id, "fid": fid,
            "place_key": f.place_key, "options": options})
    # Currency edits the actual conversion numbers (data.rates), not just the
    # markdown — a text-only edit would leave the calculator computing from the
    # stale snapshot. No resolved currency code (Babel couldn't map the country)
    # → nothing structured to edit, fall through to the markdown editor.
    data = f.data or {}
    if f.topic == "currency" and data.get("currency"):
        code = data["currency"]
        per = (data.get("rates") or {}).get(code, {})
        bases = data.get("bases") or list(settings.base_currency_list)
        rows = [{"base": b, "value": per.get(f"per_{b}")} for b in bases]
        return templates.TemplateResponse(request, "_currency_edit.html", {
            "request": request, "trip_id": trip_id, "fid": fid,
            "code": code, "place_key": f.place_key, "rows": rows})
    # Food/Events (4.5): the text you edit is the city summary above the tables;
    # the rows are edited in place, so the old generated list isn't offered.
    item_topic = f.topic in ("food", "events")
    return templates.TemplateResponse(request, "_finding_edit.html", {
        "request": request, "trip_id": trip_id, "fid": fid,
        "topic_label": ("City summary · " if item_topic else "")
                       + TOPIC_LABELS.get(f.topic, f.topic),
        "place_key": f.place_key,
        "body": (data.get("summary") or "") if item_topic else (f.body_md or "")})


@router.post("/{trip_id}/finding/{fid}/edit", response_class=HTMLResponse)
def save_finding(trip_id: str, fid: str, request: Request, body: str = Form(""),
                 langs: list[str] = Form(default=[]),
                 cur_base: list[str] = Form(default=[]),
                 cur_rate: list[str] = Form(default=[]),
                 session: Session = Depends(get_session)):
    f = _finding_or_404(session, request, trip_id, fid)
    if f is None:
        return HTMLResponse("", status_code=404)
    apply_finding_edit(session, f, body=body, langs=langs, cur_base=cur_base,
                       cur_rate=cur_rate)
    session.commit()
    return _refresh()


def finding_edit_kind(f: DiscoveryFinding) -> str:
    """What editing this finding changes (YONDER-411): `languages` (pick from
    the vetted list), `rates` (the currency's conversion numbers), `summary`
    (food/events: the city summary above the rows) or `body` (the markdown)."""
    if f.topic == "language":
        return "languages"
    if f.topic == "currency" and (f.data or {}).get("currency"):
        return "rates"
    return "summary" if f.topic in ("food", "events") else "body"


def apply_finding_edit(session: Session, f: DiscoveryFinding, *, body: str = "",
                       langs=(), cur_base=(), cur_rate=()) -> None:
    """A person's edit to their own finding — the web's editor and the API
    (YONDER-411) both save through here. Marks it edited, which on a lockable
    topic also locks it (discover/policy.py). Doesn't commit."""
    kept_history = (f.data or {}).get("history") if isinstance(f.data, dict) else None
    if f.topic == "language":
        # Rebuild the phrasebook from the picked languages (a manual override,
        # not "official"); marking edited protects it from a whole-trip re-run.
        from discover.resolvers.language import build_language_body
        from discover import langdata
        label = _bold_label(f.body_md) or f.place_key
        f.body_md, f.data, f.confidence = build_language_body(
            label, langs, official=False, phrasebook=langdata.phrasebook(session))
    elif f.topic == "currency" and (f.data or {}).get("currency"):
        # Rewrite the stored rate snapshot (units of `code` per 1 base) that the
        # calculator reads — the whole point of the fix — then regenerate the body
        # from it so text and math never diverge.
        from discover.resolvers.currency import render_currency_body
        from datetime import date as _date
        data = dict(f.data or {})
        code = data["currency"]
        per_base: dict[str, float] = {}
        for b, v in zip(cur_base, cur_rate):
            b, v = _iso_or_none(b), (v or "").strip()
            if b is None or not v:            # real ISO 4217 codes only (YONDER-293)
                continue
            try:
                fv = float(v)
            except ValueError:
                continue
            if fv > 0:
                per_base[b] = fv
        bases = [b for b in (_iso_or_none(x) for x in cur_base) if b is not None]
        as_of = _date.today().isoformat()
        data["date"] = as_of
        data["bases"] = bases
        data["rates"] = ({code: {f"per_{b}": per_base[b] for b in per_base}}
                         if per_base else {})
        f.data = data
        f.body_md = render_currency_body(
            _bold_label(f.body_md) or f.place_key, code,
            data.get("currency_name") or code, bases, per_base, as_of,
            bool(data.get("usd_useful")), source_note="manually edited")
        f.confidence = "high" if per_base else "flagged"
    elif f.topic in ("food", "events"):
        f.data = {**(f.data or {}), "summary": body.strip()}
        f.body_md = f"**{_bold_label(f.body_md) or f.place_key}**\n\n{body.strip()}"
    else:
        f.body_md = body
    if kept_history and not (f.data or {}).get("history"):
        f.data = {**(f.data or {}), "history": kept_history}   # an edit keeps earlier versions
    f.status = "edited"          # on a lockable topic this also LOCKS it (discover/policy.py)


@router.post("/{trip_id}/finding/{fid}/lock", response_class=HTMLResponse)
def lock_finding(trip_id: str, fid: str, request: Request, lock: str = Form("1"),
                 session: Session = Depends(get_session)):
    """Lock (approve) or unlock a finding on a LOCKABLE topic (plugs, visa,
    languages). Locked: neither a local Discover run nor an AI agent overwrites it.
    Unlocking returns it to draft, so the next run may refresh it."""
    from discover import policy
    f = _finding_or_404(session, request, trip_id, fid)
    if f is None or scope.trip_or_none(session, request, trip_id) is None:
        return HTMLResponse("", status_code=404)
    if not policy.is_lockable(f.topic):
        return HTMLResponse("This topic can't be locked — it's refreshed on every run.",
                            status_code=400)
    f.status = "approved" if lock == "1" else "draft"
    session.commit()
    return _refresh()


@router.get("/{trip_id}/finding/{fid}/calculator", response_class=HTMLResponse)
def currency_calculator(trip_id: str, fid: str, request: Request,
                        session: Session = Depends(get_session)):
    """The per-trip currency calculator (D-65). Computes client-side from the
    STORED rate snapshot — no live call — pivoting every currency through one home
    base so any pair converts, including local↔local on a multi-country trip. The
    pivot is chosen from the trip's own base currencies (no hardcoded CAD), so a
    non-Canadian traveller's calculator works too.

    D-195 (owner, 2026-10-13): a currency on the trip's shared rate table uses
    its LATEST stored rate there, over the Discover snapshot; still no live
    call. "Update rates for today" (calculator_refresh) appears when a rate
    shown is older than today."""
    f = _finding_or_404(session, request, trip_id, fid)
    if f is None:
        return HTMLResponse("", status_code=404)
    trip = session.get(Trip, trip_id)
    cur_findings = (session.query(DiscoveryFinding)
                    .filter(DiscoveryFinding.trip_id == trip_id,
                            DiscoveryFinding.user_id == f.user_id,
                            DiscoveryFinding.topic == "currency").all())
    # rates[code][base] = units of `code` per 1 `base` (from the snapshots).
    rates: dict[str, dict[str, float]] = {}
    as_of = None
    for cf in cur_findings:
        d = cf.data or {}
        as_of = as_of or d.get("date")
        for code, per in (d.get("rates") or {}).items():
            rates[code] = {b.replace("per_", ""): v for b, v in per.items()}
    # The home base currencies the snapshots quote (what we convert FROM). Pick
    # the pivot as the base the most currencies quote, so the table stays
    # connected even after a manual edit trimmed a base from one finding.
    all_bases: list[str] = []
    for br in rates.values():
        for b in br:
            if b not in all_bases:
                all_bases.append(b)
    ordered_bases = ([b for b in settings.base_currency_list if b in all_bases]
                     + [b for b in all_bases if b not in settings.base_currency_list])
    pivot = max(ordered_bases, default=None,
                key=lambda B: sum(1 for br in rates.values() if br.get(B)))
    # per_pivot[X] = units of X per 1 pivot, so the client converts any pair as
    # amount / per_pivot[from] * per_pivot[to].
    per_pivot: dict[str, float] = {}
    if pivot is not None:
        per_pivot[pivot] = 1.0
        for code, br in rates.items():
            if br.get(pivot):
                per_pivot[code] = br[pivot]                  # code per 1 pivot
        for code, br in rates.items():                       # other home bases
            p = br.get(pivot)
            for b, v in br.items():
                if b not in per_pivot and p and v:
                    per_pivot[b] = p / v                     # b per 1 pivot
    # The trip's shared rate table wins for the currencies it has (D-195).
    from app import rates as rates_svc
    q = trip.expense_currency if trip else None
    latest = rates_svc.latest(session, trip) if trip else {}
    if latest and q not in per_pivot:
        bridge = next((c for c in latest if c in per_pivot), None)
        if bridge is not None:                  # q per pivot, via a shared currency
            per_pivot[q] = per_pivot[bridge] * float(latest[bridge].rate)
        elif not per_pivot:
            per_pivot[q] = 1.0                  # no snapshot at all: pivot on q
    trip_dates: dict[str, str] = {}
    if q in per_pivot:
        for code, row in latest.items():
            per_pivot[code] = per_pivot[q] / float(row.rate)   # code per 1 pivot
            trip_dates[code] = row.as_of or row.rate_date
        if q not in ordered_bases:
            ordered_bases.insert(0, q)
    # Dropdown order: home bases first, then destination currencies.
    bases = [b for b in ordered_bases if b in per_pivot]
    dests = sorted(c for c in per_pivot if c not in bases)
    currencies = bases + dests
    today = rates_svc.today()
    shown = [c for c in currencies if c != q]
    stale = bool(q) and any(trip_dates.get(c, "") < today for c in shown)
    return templates.TemplateResponse(request, "_calculator.html", {
        "request": request, "trip_id": trip_id, "fid": fid,
        # The template puts these in a single-quoted data- attribute through
        # |tojson, which escapes < > & ' so no value can leave it (YONDER-293;
        # currency codes were free text from the edit form; YONDER-303).
        "currencies": currencies, "per_pivot": per_pivot,
        "as_of": as_of or "—",
        "trip_dates": sorted(trip_dates.items()), "trip_currency": q,
        "can_update": stale and scope.can_edit_trip(session, scope.user_of(request), trip),
        "default_from": bases[0] if bases else (currencies[0] if currencies else ""),
        "default_to": dests[0] if dests else (currencies[-1] if currencies else ""),
    })


@router.post("/{trip_id}/finding/{fid}/calculator/update-rates", response_class=HTMLResponse)
def calculator_refresh(trip_id: str, fid: str, request: Request,
                       session: Session = Depends(get_session)):
    """"Update rates for today" (owner, 2026-10-13): fetch today's rate onto the
    trip's shared table for every currency the calculator shows, then redraw
    it. The person asked, so this is the one live call; costs keep their rates
    (D-195). Needs edit access — the table is the trip's, not theirs."""
    from app import rates as rates_svc
    f = _finding_or_404(session, request, trip_id, fid)
    trip = session.get(Trip, trip_id)
    if f is None or trip is None:
        return HTMLResponse("", status_code=404)
    if not trip.expense_currency:         # view-only was already refused (trip_or_none)
        return HTMLResponse("", status_code=400)
    codes = set()
    for cf in (session.query(DiscoveryFinding)
               .filter(DiscoveryFinding.trip_id == trip_id,
                       DiscoveryFinding.user_id == f.user_id,
                       DiscoveryFinding.topic == "currency").all()):
        codes.update((cf.data or {}).get("rates") or {})
    codes.update(rates_svc.latest(session, trip))
    for code in sorted(c for c in codes if c != trip.expense_currency):
        try:
            rates_svc.refresh(session, trip, getattr(scope.user_of(request), "id", None),
                              code)
        except ValueError:
            pass                    # not quoted / feed down: keep the stored rate
    session.commit()
    return currency_calculator(trip_id, fid, request, session)


# ----------------------------------------------------------------- planning (3.1)

from app.models import (PackingItem, PackingPlan,   # noqa: E402
                        DiscoveryProfile, Bag, InventoryItem, PackingTemplate)

# Packing categories in the order a list shows them.
PACK_CAT_ORDER = ["documents", "health", "clothing", "footwear", "toiletries",
                  "tech", "activity", "gear"]
PACK_CAT_LABELS = {"documents": "Documents", "health": "Health",
                   "clothing": "Clothing", "footwear": "Footwear",
                   "toiletries": "Toiletries", "tech": "Tech",
                   "activity": "Activity gear",
                   # 5.0: packing cubes and other organisers (SPEC-5 §6.3).
                   "gear": "Bags and organisers"}

# ---- Discovery Profile vocabularies (3.2, SPEC-3.2 §2.2) --------------------
# Constraint-first (D-87): dietary/dislikes/budget/mobility SUBTRACT or bound;
# drink/activity interests ADD search queries. Closed vocabularies map to the
# resolvers' SearXNG query templates; dietary allows custom strings (D-93) but
# the form offers the standard set as checkboxes.
DISCOVERY_DIETARY = [("vegetarian", "Vegetarian"), ("vegan", "Vegan"),
                     ("halal", "Halal"), ("kosher", "Kosher"),
                     ("gluten_free", "Gluten-free"), ("dairy_free", "Dairy-free")]
DISCOVERY_DRINKS = [("craft_beer", "Craft beer"), ("distilleries", "Distilleries"),
                    ("wineries", "Wineries"), ("coffee", "Coffee"), ("tea", "Tea"),
                    ("non_alcoholic", "Non-alcoholic")]
DISCOVERY_ACTIVITIES = [("markets", "Markets"), ("hidden_gems", "Hidden gems"),
                        ("museums", "Museums"), ("outdoor", "Outdoor"),
                        ("historical", "Historical"), ("nightlife", "Nightlife"),
                        ("sports", "Sports"), ("shopping", "Shopping"),
                        ("wellness", "Wellness"), ("cooking_classes", "Cooking classes"),
                        ("live_music", "Live music"), ("architecture", "Architecture")]
# Budget ceiling (D-88): $/$$/$$$/$$$$, 0 = no limit. Integer, a ceiling not a floor.
DISCOVERY_BUDGET = [(0, "No limit"), (1, "$"), (2, "$$"), (3, "$$$"), (4, "$$$$")]
DISCOVERY_MOBILITY = [("no_limits", "No limits"),
                      ("moderate", "Moderate — some walking is fine"),
                      ("limited", "Limited — minimal walking or stairs"),
                      ("wheelchair", "Wheelchair accessible only")]


DISCOVERY_NOTES_MAX = 2000
_ACTIVITY_KEYS = frozenset(k for k, _ in DISCOVERY_ACTIVITIES)


def effective_activities(keys) -> list[str]:
    """The activity interests a search adds. Every one ticked means the generic
    mix, the same as none (YONDER-328, 5.0 plan decision 4): new profiles start
    all ticked, and twelve extra query sets on every run would only slow it."""
    keys = [k for k in keys or [] if k in _ACTIVITY_KEYS]
    return [] if set(keys) >= _ACTIVITY_KEYS else keys


def _discovery_default() -> dict:
    """A blank profile — "show me everything, no constraints" (SPEC-3.2 §2.2).
    Cuisines are discover/cuisines.py keys (YONDER-328)."""
    return {
        "food": {"dietary_restrictions": [], "cuisine_dislikes": [], "cuisine_likes": [],
                 "allergies": "", "budget_ceiling": 0, "prefer_local": False},
        "drink": {"interests": []},
        "activity": {"interests": []},
        "practical": {"mobility": "no_limits"},
    }


PACK_BAG_OPTS = [("backpack", "backpack"), ("carry_on", "carry-on"),
                 ("checked", "checked")]
_PACK_BAG_LABELS = dict(PACK_BAG_OPTS)


def _bag_inventory(session: Session, user) -> list[Bag]:
    # 5.0 (SPEC-5 §6.6): bags are the person's own, never another traveller's.
    return (session.query(Bag).filter(Bag.enabled.is_(True), scope.own_filter(Bag, user))
            .order_by(Bag.kind, Bag.label).all())


def _bag_option_label(b: Bag) -> str:
    return f"{b.label} · {b.capacity}" if b.capacity else b.label


def _latest_plan(session: Session, trip_id: str, user_id=None) -> PackingPlan | None:
    return (session.query(PackingPlan)
            .filter(PackingPlan.trip_id == trip_id, PackingPlan.user_id == user_id)
            .order_by(PackingPlan.generated_at.desc()).first())


def _bag_options(session: Session, user, trip_id: str | None = None) -> list[dict]:
    """The per-item bag dropdown's choices: the bags picked for this trip
    (D-232), else the owner's real bag inventory (Packing profile → Inventory)
    once they have one, else the generic carry-on / checked / backpack
    categories — the zero-setup default, same DB-is-truth-else-fallback
    pattern as the packing catalog (D-84)."""
    rows = _bag_inventory(session, user)
    if rows and trip_id:
        plan = _latest_plan(session, trip_id, user.id if user else None)
        picked = set((plan.bag_ids if plan else None) or [])
        rows = [b for b in rows if b.id in picked] or rows
    if rows:
        return [{"value": b.id, "label": _bag_option_label(b)} for b in rows]
    return [{"value": v, "label": t} for v, t in PACK_BAG_OPTS]


def _bag_valid_values(session: Session, user) -> set[str]:
    """Everything a `bag` field may legally be set to: the generic values
    (always valid, so old rows/tests keep working even once an inventory
    exists) plus any currently-enabled Bag id."""
    return set(_PACK_BAG_LABELS) | {b.id for b in _bag_inventory(session, user)}


def _bag_label_lookup(session: Session, user) -> dict[str, str]:
    """id/generic-value -> display label, for rendering an item's CURRENT
    bag even if it's since been disabled/deleted, or is a legacy generic
    value no longer offered once a real inventory exists — never silently
    mislabel a row just because it fell out of the active option list."""
    lookup = dict(_PACK_BAG_LABELS)
    for b in session.query(Bag).filter(scope.own_filter(Bag, user)):   # incl. disabled
        lookup[b.id] = _bag_option_label(b)
    return lookup


def _packing_item_view(i: PackingItem, bag_labels: dict[str, str]) -> dict:
    return {"id": i.id, "label": i.label, "category": i.category,
            "quantity": i.quantity, "bag": i.bag,
            "bag_label": bag_labels.get(i.bag, i.bag or "checked"),
            "reason": i.reason, "source": i.source, "status": i.status,
            "swap_for": i.swap_for, "packed": i.status == "packed",
            "edited": i.edited}


def _pack_identity(request):
    """(user_id, traveler_id) for the viewing user — packing is per-user (D-123).
    Both None when auth is off → the legacy shared plan."""
    u = scope.user_of(request)
    return (u.id if u else None), (getattr(u, "traveler_id", None) if u else None)


def _packing_for(session: Session, user) -> str:
    """Whose list this is: lists are always one person's (D-123, SPEC-5 §6.7.8)."""
    from app.models import TravelerIdentity
    if user is not None:
        t = session.get(TravelerIdentity, user.traveler_id) if user.traveler_id else None
        return t.display_name if t else user.username
    t = session.query(TravelerIdentity).filter_by(kind="self").first()
    return t.display_name if t else ""


def _litres(v: float) -> str:
    return f"{v:.0f} L" if v >= 10 else f"{v:.1f} L".replace(".0 L", " L")


def _packing_bags_context(session: Session, plan, items: list, user) -> dict:
    """Bags for this trip and what fits (SPEC-5 §6.10, D-232): the picked
    bags' fill, the bags to add, and with none picked, a suggestion."""
    from planning import bags as bagfit
    from planning.runner import bag_infos, fit_lines, load_profile, picked_bags
    uid = user.id if user else None
    mine = bag_infos(session, uid)
    picked = picked_bags(session, plan, uid)
    lines = fit_lines(session, items, uid)
    rep = bagfit.fit(lines, picked)
    fills = [{"id": f.bag.id, "label": f.bag.label,
              "used": _litres(f.used), "over": f.over,
              "capacity": _litres(f.bag.capacity) if f.bag.capacity else "",
              "usable": _litres(bagfit.usable(f.bag)) if f.bag.capacity else ""}
             for f in rep.fills]
    suggestion = None
    if not picked and lines and mine:
        prof = load_profile(session, getattr(user, "traveler_id", None),
                            owner=user is None, account=uid)
        found = bagfit.suggest(rep.total, mine,
                               one_bag=prof.get("packing_style") == "one_bag")
        if found:
            suggestion = {"ids": ",".join(b.id for b in found),
                          "label": " + ".join(
                              f"{b.label} ({_litres(b.capacity)})" for b in found)}
        elif any(b.capacity for b in mine):
            suggestion = {"ids": "", "label": ""}      # none of them holds it
    picked_ids = {b.id for b in picked}
    return {
        # A hand-added line goes where a checked-bag item would (§6.10.4).
        "packing_bag_default": bagfit.assign("checked", picked) or "checked",
        "packing_bags": mine,
        "packing_bag_fills": fills,
        "packing_bag_add": [{"id": b.id, "label": b.label} for b in mine
                            if b.id not in picked_ids],
        "packing_bag_total": _litres(rep.total) if lines else "",
        "packing_bag_elsewhere": _litres(rep.elsewhere) if rep.elsewhere >= 0.5 else "",
        "packing_bag_suggestion": suggestion,
        "packing_bags_no_capacity": bool(mine) and not any(b.capacity for b in mine),
    }


def _packing_context(session: Session, trip_id: str, user=None) -> dict:
    user_id = user.id if user else None
    items = (session.query(PackingItem)
             .filter(PackingItem.trip_id == trip_id,
                     PackingItem.user_id == user_id).all())
    plan = (session.query(PackingPlan)
            .filter(PackingPlan.trip_id == trip_id, PackingPlan.user_id == user_id)
            .order_by(PackingPlan.generated_at.desc()).first())
    from planning.runner import PROFILE_REQUIRED, PROFILE_URL, profile_ready
    # Since 5.0 a plan's "archetypes" are the person's templates it applied
    # (D-230); the picker offers their other templates.
    chosen_arch = (plan.archetypes if plan else None) or []
    chosen_ids = {a.get("id") for a in chosen_arch}
    own_templates = (session.query(PackingTemplate)
                     .filter(PackingTemplate.user_id == user_id)
                     .order_by(PackingTemplate.name).all())
    included = [i for i in items if i.status in ("draft", "packed")]
    omitted = [i for i in items if i.status == "omitted"]
    suggested = sorted((i for i in items if i.status == "suggested"),
                       key=lambda i: (i.category, i.label.lower()))
    bag_labels = _bag_label_lookup(session, user)
    grouped: dict[str, list] = {}
    for i in included:
        grouped.setdefault(i.category, []).append(i)
    cats = []
    for cat in PACK_CAT_ORDER:
        rows = grouped.get(cat)
        if rows:
            rows.sort(key=lambda x: x.label)
            # NB: key is "rows", not "items" — Jinja's `grp.items` would resolve
            # to the dict's built-in items() method, not this list.
            cats.append({"category": cat, "label": PACK_CAT_LABELS.get(cat, cat),
                         "rows": [_packing_item_view(r, bag_labels) for r in rows],
                         "packed": sum(1 for r in rows if r.status == "packed"),
                         "total": len(rows)})
    return {
        "packing_cats": cats,
        "packing_omitted": [_packing_item_view(i, bag_labels) for i in omitted],
        "packing_bag_options": _bag_options(session, user, trip_id),
        **_packing_bags_context(session, plan, items, user),
        "packing_has": bool(included),
        "packing_warnings": (plan.warnings if plan else None) or [],
        "packing_tasks": (plan.tasks if plan else None) or [],
        "packing_archetypes": chosen_arch,
        "packing_archetype_options": [{"id": t.id, "label": t.name} for t in own_templates
                                      if t.id not in chosen_ids],
        "packing_suggested": [_packing_item_view(i, bag_labels) for i in suggested],
        # SPEC-5 §6.8: no saved questionnaire, no list; an older plan stays
        # readable under the same message.
        "packing_needs_profile": not profile_ready(
            session, getattr(user, "traveler_id", None), owner=user is None,
            account=user.id if user else None),
        "packing_profile_msg": PROFILE_REQUIRED, "packing_profile_url": PROFILE_URL,
        "packing_for": _packing_for(session, user),
        "packing_manual": bool(plan and plan.manual_archetypes),
        "packing_when": plan.generated_at.strftime("%Y-%m-%d %H:%M")
        if plan and plan.generated_at else "",
        "packing_failed": bool(plan and plan.status == "failed"),
    }


@router.post("/{trip_id}/pack", response_class=HTMLResponse)
def generate_packing_plan_route(trip_id: str, request: Request,
                                session: Session = Depends(get_session)):
    """Generate (or re-generate) the Packing Plan and reload the detail. Preserves
    your ticked-off / removed items."""
    from app.resolving import load_homes_for_user
    from planning.runner import generate_plan
    trip = scope.trip_or_none(session, request, trip_id, own=True)
    if trip is None:
        return HTMLResponse("", status_code=404)
    from planning.runner import PackingProfileRequired
    uid, tid = _pack_identity(request)
    try:
        generate_plan(session, trip, resolve_airport=_airport_resolver(),
                      geocoder=_photon(), home_profiles=load_homes_for_user(session, uid),
                      user_id=uid, traveler_id=tid)
    except PackingProfileRequired:
        pass                        # the section says so, with the link (§6.8)
    return _redirect(f"/trips/{trip_id}")


def _current_archetype_ids(session: Session, trip_id: str, user_id=None) -> list[str]:
    plan = (session.query(PackingPlan)
            .filter(PackingPlan.trip_id == trip_id, PackingPlan.user_id == user_id)
            .order_by(PackingPlan.generated_at.desc()).first())
    return [a.get("id") for a in ((plan.archetypes if plan else None) or [])
            if a.get("id")]


def regenerate_with_templates(session: Session, trip: Trip, uid, tid,
                              ids: list[str]) -> None:
    """Re-generate ONE person's list (D-123) with their explicit set of
    templates (SPEC-5 §6.7.3); an empty set goes back to what the trip
    suggests. The web and the API (YONDER-411) both go through here. Raises
    PackingProfileRequired before the questionnaire is answered."""
    from app.resolving import load_homes_for_user
    from planning.runner import generate_plan
    generate_plan(session, trip, resolve_airport=_airport_resolver(),
                  geocoder=_photon(), home_profiles=load_homes_for_user(session, uid),
                  manual_archetypes=ids, user_id=uid, traveler_id=tid)


def _regenerate_with_archetypes(request: Request, session: Session, trip: Trip,
                                ids: list[str]) -> HTMLResponse:
    from planning.runner import PackingProfileRequired
    uid, tid = _pack_identity(request)
    try:
        regenerate_with_templates(session, trip, uid, tid, ids)
    except PackingProfileRequired:
        pass
    return templates.TemplateResponse(request, "_packing_section.html",
        {"request": request, "trip": {"id": trip.id},
         **_packing_context(session, trip.id, scope.user_of(request))})


@router.post("/{trip_id}/pack/templates/add", response_class=HTMLResponse)
def add_pack_template_route(trip_id: str, request: Request, template_id: str = Form(""),
                            session: Session = Depends(get_session)):
    """Apply one of the person's templates to this trip's list and re-generate
    with their explicit set (SPEC-5 §6.7.3; what the trip suggests is the
    starting point). Only their own templates (§6.6)."""
    trip = scope.trip_or_none(session, request, trip_id, own=True)
    if trip is None:
        return HTMLResponse("", status_code=404)
    uid = _pack_identity(request)[0]
    mine = {t for (t,) in session.query(PackingTemplate.id)
            .filter(PackingTemplate.user_id == uid)}
    ids = _current_archetype_ids(session, trip_id, uid)
    if template_id in mine and template_id not in ids:
        ids.append(template_id)
    return _regenerate_with_archetypes(request, session, trip, ids)


@router.post("/{trip_id}/pack/templates/remove", response_class=HTMLResponse)
def remove_pack_template_route(trip_id: str, request: Request, template_id: str = Form(""),
                               session: Session = Depends(get_session)):
    """Take a template off this trip's list and re-generate. Taking the last one
    off goes back to what the trip suggests on the next generate."""
    trip = scope.trip_or_none(session, request, trip_id, own=True)
    if trip is None:
        return HTMLResponse("", status_code=404)
    ids = [i for i in _current_archetype_ids(session, trip_id, _pack_identity(request)[0])
           if i != template_id]
    return _regenerate_with_archetypes(request, session, trip, ids)


def _set_trip_bags(request: Request, session: Session, trip: Trip,
                   ids: list[str]) -> HTMLResponse:
    """Store the trip's picked bags and put the lines in them, without
    re-generating (SPEC-5 §6.10.1). No list yet: generate one with them."""
    from planning.runner import PackingProfileRequired
    uid, tid = _pack_identity(request)
    try:
        set_trip_bags(session, trip, uid, tid, ids)
    except PackingProfileRequired:
        pass
    return templates.TemplateResponse(request, "_packing_section.html",
        {"request": request, "trip": {"id": trip.id},
         **_packing_context(session, trip.id, scope.user_of(request))})


def set_trip_bags(session: Session, trip: Trip, uid, tid, ids: list[str]) -> list[str]:
    """Store ONE person's picked bags for a trip and put their lines in them,
    without re-generating (SPEC-5 §6.10.1); with no list yet, generate one with
    them. Only their own bags count (§6.6). The web and the API (YONDER-411)
    both go through here. Returns the ids kept. Raises PackingProfileRequired
    when there's no list and the questionnaire isn't answered."""
    from planning.runner import bag_infos, generate_plan, reassign_bags
    mine = {b.id for b in bag_infos(session, uid)}
    ids = list(dict.fromkeys(i for i in ids if i in mine))
    plan = _latest_plan(session, trip.id, uid)
    if plan is None:
        from app.resolving import load_homes_for_user
        generate_plan(session, trip, resolve_airport=_airport_resolver(),
                      geocoder=_photon(), home_profiles=load_homes_for_user(session, uid),
                      bag_ids=ids, user_id=uid, traveler_id=tid)
    else:
        plan.bag_ids = ids or None
        reassign_bags(session, plan, uid, tid)
        session.commit()
    return ids


def _current_bag_ids(session: Session, trip_id: str, user_id=None) -> list[str]:
    plan = _latest_plan(session, trip_id, user_id)
    return list((plan.bag_ids if plan else None) or [])


@router.post("/{trip_id}/pack/bags/add", response_class=HTMLResponse)
def add_pack_bag_route(trip_id: str, request: Request, bag_id: str = Form(""),
                       session: Session = Depends(get_session)):
    """Pick one of the person's bags for this trip (D-232). `bag_id` may be
    several, comma-separated: "Use it" on a suggested pair."""
    trip = scope.trip_or_none(session, request, trip_id, own=True)
    if trip is None:
        return HTMLResponse("", status_code=404)
    ids = _current_bag_ids(session, trip_id, _pack_identity(request)[0])
    ids += [b.strip() for b in bag_id.split(",") if b.strip()]
    return _set_trip_bags(request, session, trip, ids)


@router.post("/{trip_id}/pack/bags/remove", response_class=HTMLResponse)
def remove_pack_bag_route(trip_id: str, request: Request, bag_id: str = Form(""),
                          session: Session = Depends(get_session)):
    trip = scope.trip_or_none(session, request, trip_id, own=True)
    if trip is None:
        return HTMLResponse("", status_code=404)
    ids = [i for i in _current_bag_ids(session, trip_id, _pack_identity(request)[0])
           if i != bag_id]
    return _set_trip_bags(request, session, trip, ids)


def _pack_count_oob(session: Session, trip_id: str, category: str, user_id=None) -> str:
    """An out-of-band swap for a category's packed/total badge, so an inline
    row change keeps the header count honest without a page reload. Scoped to the
    user's own items (D-123)."""
    rows = (session.query(PackingItem)
            .filter(PackingItem.trip_id == trip_id,
                    PackingItem.user_id == user_id,
                    PackingItem.category == category,
                    PackingItem.status.in_(("draft", "packed"))).all())
    packed = sum(1 for r in rows if r.status == "packed")
    return (f'<span class="bp-group-count" id="pc-{category}" '
            f'hx-swap-oob="true">{packed}/{len(rows)}</span>')


def _pack_fit_oob(session: Session, trip_id: str, user) -> str:
    """The bag fit, out-of-band, so a quantity or bag change on one row keeps
    "About 31 L of your 40 L" honest without re-rendering the list (D-232)."""
    uid = user.id if user else None
    items = (session.query(PackingItem)
             .filter(PackingItem.trip_id == trip_id, PackingItem.user_id == uid).all())
    ctx = _packing_bags_context(session, _latest_plan(session, trip_id, uid), items, user)
    return templates.env.get_template("_packing_bags.html").render(
        trip={"id": trip_id}, oob=True, read_only=False, **ctx)


def _pack_item_row(request: Request, trip_id: str, session: Session,
                   i: PackingItem) -> HTMLResponse:
    user = scope.user_of(request)
    row_html = templates.env.get_template("_packing_item.html").render(
        trip_id=trip_id, i=_packing_item_view(i, _bag_label_lookup(session, user)),
        packing_bag_options=_bag_options(session, user, trip_id))
    return HTMLResponse(row_html + _pack_count_oob(session, trip_id, i.category, i.user_id)
                        + _pack_fit_oob(session, trip_id, user))


# NB: these three (qty/bag/label) MUST be registered before the generic
# .../{action} route below — FastAPI/Starlette match routes in registration
# order, and .../{item_id}/{action} is shaped identically to .../{item_id}/qty,
# so it would swallow these requests first (as "qty"/"bag"/"label" not being a
# recognized action → a 400) if it came first.
@router.post("/{trip_id}/pack-item/{item_id}/qty", response_class=HTMLResponse)
def packing_item_qty(trip_id: str, item_id: str, request: Request,
                     quantity: int = Form(...),
                     session: Session = Depends(get_session)):
    """A line-item edit (not a master-catalog change): tweak how many of this
    item this trip needs — "2 pairs of jeans" doesn't always mean 2. Marks the
    row `edited` so a later re-generate never overwrites it back."""
    i = session.get(PackingItem, item_id)
    uid = _pack_identity(request)[0]
    if (i is None or i.trip_id != trip_id or i.user_id != uid
            or scope.trip_or_none(session, request, trip_id, own=True) is None):
        return HTMLResponse("", status_code=404)
    i.quantity = max(1, min(99, quantity))
    i.edited = True
    session.commit()
    return _pack_item_row(request, trip_id, session, i)


@router.post("/{trip_id}/pack-item/{item_id}/bag", response_class=HTMLResponse)
def packing_item_bag(trip_id: str, item_id: str, request: Request,
                     bag: str = Form(...), session: Session = Depends(get_session)):
    """Which bag this line goes in — a specific bag from the owner's inventory
    (Packing profile → Inventory) once they have one, else the generic backpack /
    carry-on / checked categories — set per item, per trip, independent of the
    catalog's default load-out."""
    i = session.get(PackingItem, item_id)
    uid = _pack_identity(request)[0]
    if (i is None or i.trip_id != trip_id or i.user_id != uid
            or scope.trip_or_none(session, request, trip_id, own=True) is None):
        return HTMLResponse("", status_code=404)
    if bag not in _bag_valid_values(session, scope.user_of(request)):
        return HTMLResponse("", status_code=400)
    i.bag = bag
    i.edited = True
    session.commit()
    return _pack_item_row(request, trip_id, session, i)


@router.post("/{trip_id}/pack-item/{item_id}/label", response_class=HTMLResponse)
def packing_item_label(trip_id: str, item_id: str, request: Request,
                       label: str = Form(...),
                       session: Session = Depends(get_session)):
    """Rename a line in place — e.g. swap "Jeans" for "Slacks" without touching
    the master packing catalog."""
    i = session.get(PackingItem, item_id)
    uid = _pack_identity(request)[0]
    if (i is None or i.trip_id != trip_id or i.user_id != uid
            or scope.trip_or_none(session, request, trip_id, own=True) is None):
        return HTMLResponse("", status_code=404)
    label = label.strip()[:128]
    if not label:
        return HTMLResponse("", status_code=400)
    i.label = label
    i.edited = True
    session.commit()
    return _pack_item_row(request, trip_id, session, i)


def _own_suggestion(session: Session, i: PackingItem, uid) -> None:
    """"Add to inventory" on a suggested line (SPEC-5 §6.7.4, D-231): the
    person now owns it, so it joins their inventory and the line becomes an
    ordinary one, keyed as the owned item so a re-generate finds it."""
    from planning import catalog
    type_key = i.item_key.split(":", 1)[1] if i.item_key.startswith("suggest:") else None
    it = catalog.items(session).get(type_key or "") or {}
    row = InventoryItem(user_id=uid, type_key=type_key, label=i.label,
                        category=i.category, tags=list(it.get("tags") or []),
                        quantity=max(1, i.quantity or 1))
    session.add(row)
    session.flush()
    i.inventory_item_id = row.id
    i.item_key = f"inv:{row.id}"
    i.status = "draft"
    i.source = "inventory"


@router.post("/{trip_id}/pack-item/{item_id}/{action}", response_class=HTMLResponse)
def packing_item_action(trip_id: str, item_id: str, action: str, request: Request,
                        session: Session = Depends(get_session)):
    """Toggle one packing item and answer INLINE — no page reload (D-85). pack /
    unpack / remove swap just the row (+ the category count out-of-band); keep
    (bring back an omitted item, which crosses sections) re-renders the section."""
    i = session.get(PackingItem, item_id)
    uid = _pack_identity(request)[0]
    if (i is None or i.trip_id != trip_id or i.user_id != uid
            or scope.trip_or_none(session, request, trip_id, own=True) is None):
        return HTMLResponse("", status_code=404)
    if action == "pack":
        i.status = "packed"
    elif action == "unpack":
        i.status = "draft"
    elif action == "remove":
        i.status = "removed"
    elif action in ("restore", "keep"):        # keep = bring back an omitted item
        i.status = "draft"
    elif action == "own" and i.status == "suggested":
        _own_suggestion(session, i, uid)
    else:
        return HTMLResponse("", status_code=400)
    category = i.category
    session.commit()

    if action in ("keep", "restore", "own"):
        trip = scope.trip_or_none(session, request, trip_id, own=True)
        return templates.TemplateResponse(request, "_packing_section.html",
                                          {"request": request, "trip": trip,
                                           **_packing_context(session, trip_id,
                                                              scope.user_of(request))})
    user = scope.user_of(request)
    row_html = "" if action == "remove" else templates.env.get_template(
        "_packing_item.html").render(
            trip_id=trip_id, i=_packing_item_view(i, _bag_label_lookup(session, user)),
            packing_bag_options=_bag_options(session, user, trip_id))
    return HTMLResponse(row_html + _pack_count_oob(session, trip_id, category, uid)
                        + _pack_fit_oob(session, trip_id, user))


@router.post("/{trip_id}/pack-item/add", response_class=HTMLResponse)
def packing_item_add(trip_id: str, request: Request, category: str = Form(...),
                     label: str = Form(...), quantity: int = Form(1),
                     bag: str = Form("checked"),
                     session: Session = Depends(get_session)):
    """Add a custom line to a category — the other half of a line-item edit
    ("remove the jeans, add a pair of slacks instead") that doesn't fit into
    editing an existing row. Never touched by a re-generate (`edited=True`)."""
    trip = scope.trip_or_none(session, request, trip_id, own=True)
    if trip is None:
        return HTMLResponse("", status_code=404)
    label = label.strip()[:128]
    if (category not in PACK_CAT_LABELS or not label
            or bag not in _bag_valid_values(session, scope.user_of(request))):
        return HTMLResponse("", status_code=400)
    uid = _pack_identity(request)[0]
    item = PackingItem(trip_id=trip_id, user_id=uid,
                       item_key=f"custom:{uuid.uuid4().hex}",
                       label=label, category=category,
                       quantity=max(1, min(99, quantity)), bag=bag,
                       source="custom", status="draft", edited=True)
    session.add(item)
    session.commit()
    return templates.TemplateResponse(request, "_packing_section.html",
        {"request": request, "trip": trip,
         **_packing_context(session, trip_id, scope.user_of(request))})


def _profile_row(session: Session, traveler_id=None, owner: bool = False, *, account=None):
    """The packing profile to DISPLAY for one person (D-123, 4.1) — their own;
    never another person's. See planning.runner.profile_row."""
    from planning.runner import profile_row
    return profile_row(session, traveler_id, owner=owner, account=account)


# The packing profile page (5.0: questionnaire, inventory, templates) lives in
# app/trips/packing_settings.py.


def _zones() -> list[tuple[str, str]]:
    """(zone, readable label) for the time-zone picker (YONDER-321)."""
    from app.clock import zone_options
    return zone_options()


# CLDR "territories" that aren't countries someone holds a passport of.
_NOT_COUNTRIES = {"EU", "EZ", "UN", "ZZ", "QO"}


def _country_options() -> list[tuple[str, str]]:
    """(ISO-2 code, "India") for the nationality picker (YONDER-320), sorted by
    name. The value saved stays the two-letter code visa research uses."""
    from babel import Locale
    names = Locale("en").territories
    return sorted(((code, name) for code, name in names.items()
                   if len(code) == 2 and code.isalpha() and code not in _NOT_COUNTRIES),
                  key=lambda c: c[1])


def _currency_options() -> list[tuple[str, str]]:
    """(code, "CAD — Canadian Dollar") for every ISO-4217 currency Babel knows,
    for the travel-profile base-currency picker. Sorted by code."""
    from babel.numbers import list_currencies, get_currency_name
    opts = []
    for c in list_currencies():
        try:
            name = get_currency_name(c, locale="en")
        except Exception:
            name = c
        opts.append((c, f"{c} — {name}"))
    return sorted(opts)


@router.get("/settings/travel-profile", response_class=HTMLResponse)
def edit_travel_profile(request: Request, session: Session = Depends(get_session)):
    """A user edits THEIR OWN traveller's personal attributes (D-124): nationality
    (for visa research), base currency (for discovery currency conversion),
    name-on-ticket aliases, notes. Whose seat an AirTrail flight is comes from
    the AirTrail connection, not from here (YONDER-322). Not in the admin tables —
    travel is personal. Someone may edit it FOR a traveller with no account: an
    admin, or for a household's person its managers (app/acting.py)."""
    from app.acting import acting_for
    acting = acting_for(session, request)
    trav = acting.traveler
    # D-294: another account's details are shown to nobody else; the name is.
    return templates.TemplateResponse(request, "travel_profile.html",
        {"request": request, "trav": trav, "no_traveller": trav is None,
         "details": who.details(trav, acting.account),
         "anothers": who.notice(trav, acting.account, "details"),
         "acting": acting, "currencies": _currency_options(), "zones": _zones(),
         "countries": _country_options(),
         "saved": False})


@router.post("/settings/travel-profile", response_class=HTMLResponse)
def save_travel_profile(request: Request, nationality: str = Form(""),
                        base_currency: str = Form(""), timezone: str = Form(""),
                        aliases: str = Form(""), display_name: str = Form(""),
                        notes: str = Form(""), session: Session = Depends(get_session)):
    from sqlalchemy.orm.attributes import flag_modified
    from babel.numbers import list_currencies
    from app.acting import acting_for
    acting = acting_for(session, request, write=True)
    trav = acting.traveler
    if trav is None:
        return templates.TemplateResponse(request, "travel_profile.html",
            {"request": request, "trav": None, "no_traveller": True, "acting": acting,
             "details": who.details(None, None), "currencies": _currency_options(), "zones": _zones(),
         "countries": _country_options(), "saved": False})
    who.start_over(session, trav, acting.account, "details")
    nat = (nationality or "").strip().upper()
    # A real ISO-2 country only (YONDER-320); a code saved before the picker
    # existed is kept rather than silently cleared.
    trav.nationality = (nat if nat in {c for c, _ in _country_options()}
                        or nat == (trav.nationality or "") else None) or None
    bc = (base_currency or "").strip().upper()
    trav.base_currency = bc if bc in set(list_currencies()) else None
    from app.clock import valid_zone
    trav.timezone = valid_zone(timezone)            # their own "now" (YONDER-219, D-187)
    trav.aliases = [a.strip() for a in (aliases or "").splitlines() if a.strip()]
    flag_modified(trav, "aliases")
    trav.notes = (notes or "").strip()[:512] or None
    who.profile_saved(session, trav.id, acting.account, "details")
    name_error = _rename_traveler(session, trav, display_name)
    session.commit()
    session.refresh(trav)
    return templates.TemplateResponse(request, "travel_profile.html",
        {"request": request, "trav": trav, "no_traveller": False, "acting": acting,
         "details": who.details(trav, acting.account),
         "currencies": _currency_options(), "zones": _zones(),
         "countries": _country_options(), "saved": True, "name_error": name_error})


def _rename_traveler(session: Session, trav: TravelerIdentity, name: str) -> str:
    """A person renames their own traveller (YONDER-319): basic set-up needs no
    admin. Names stay unique, so a taken name is refused with a reason rather
    than merged; joining two travellers into one stays an admin action (D-204).
    A blank name keeps the current one. Returns an error message or ""."""
    name = (name or "").strip()[:128]
    if not name or name == trav.display_name:
        return ""
    if trav.household_id is not None:
        # SPEC-16: a manager renames someone they look after. Only the household's
        # names count: nobody else's can be tried out here, another manager's included.
        from app import households
        if households._used_here(session, trav.household_id, name, but=trav.id):
            return f"The name {name} is in use, so it wasn't changed."
        trav.display_name = name
        return ""
    taken = (session.query(TravelerIdentity)
             .filter(scope.own_people(),
                     func.lower(TravelerIdentity.display_name) == name.lower(),
                     TravelerIdentity.household_id.is_(None),     # nobody learns of those
                     TravelerIdentity.id != trav.id).first())
    if taken is not None:
        return (f"There's already a traveller called {name}, so the name wasn't changed. "
                "If that's you, an admin can join the two.")
    trav.display_name = name
    return ""


# ---- Discovery Profile editor (3.2, SPEC-3.2 §11.1) ------------------------

def _discovery_profile_row(session: Session, traveler: TravelerIdentity | None,
                           owner: bool = False, *, account) -> DiscoveryProfile | None:
    """What `account` may see of one person's discovery profile: the row, or None
    when it is another account's (D-289, who.profile_hidden). `account` is the
    signed-in person's id for their own traveller, None for someone looking
    after the traveller, who.ANYONE with auth off. Every reader comes through
    here; only the merge for a trip and a save use the stored row itself."""
    if who.profile_hidden(traveler, account):
        return None
    return _stored_discovery_row(session, traveler, owner)


def _stored_discovery_row(session: Session, traveler: TravelerIdentity | None,
                          owner: bool = False) -> DiscoveryProfile | None:
    """ONE person's discovery profile (4.1, D-95: exactly one per person). The
    row on their traveller; for the `self` traveller, with auth off, the row that
    names nobody counts too (it was the owner's). With sign-in on nobody gets that
    one: nothing says whose it is (D-294). Nobody else ever sees another person's
    profile — no traveller, or no row yet, means a blank profile. (Trip editors
    see only the constraints of the people who said yes, combined and
    unattributed: D-251, D-289, trip_preferences.py.) `owner` (auth
    off, single-user): with no traveller at all, the unassigned row."""
    if traveler is None:
        if not owner or settings.auth_required:
            return None
        return (session.query(DiscoveryProfile)
                .filter(DiscoveryProfile.traveler_id.is_(None))
                .order_by(DiscoveryProfile.created_at).first())
    own = (session.query(DiscoveryProfile)
           .filter(DiscoveryProfile.traveler_id == traveler.id)
           .order_by(DiscoveryProfile.created_at).first())
    if own is not None or traveler.kind != "self" or settings.auth_required:
        return own
    return (session.query(DiscoveryProfile)
            .filter(DiscoveryProfile.traveler_id.is_(None))
            .order_by(DiscoveryProfile.created_at).first())


def discovery_profile_public(session: Session, traveler: TravelerIdentity | None,
                             owner: bool = False, user_id: str | None = None) -> dict:
    """ONE person's discovery profile for an AI agent (4.5, MCP/API): the same
    preferences the local Discover run shapes its research with, each value
    with its label, their free-text notes for agents, the rows they hid as
    "not my thing" (`user_id`'s, across trips), and how to apply it all. Only
    ever the caller's own."""
    from discover import cuisines
    from discover.items import dislikes as hidden_dislikes
    account = who.ANYONE if owner else user_id
    row = _discovery_profile_row(session, traveler, owner, account=account)
    d = _discovery_default()
    v = {**d, **((row.values if row else None) or {})}
    food = {**d["food"], **(v.get("food") or {})}
    drink = {**d["drink"], **(v.get("drink") or {})}
    activity = {**d["activity"], **(v.get("activity") or {})}
    practical = {**d["practical"], **(v.get("practical") or {})}
    diet_l, drink_l, act_l = (dict(DISCOVERY_DIETARY), dict(DISCOVERY_DRINKS),
                              dict(DISCOVERY_ACTIVITIES))
    budget = food.get("budget_ceiling") or 0
    mob = practical.get("mobility") or "no_limits"

    def tagged(keys, labels):
        return [{"key": k, "label": labels.get(k, k)} for k in keys or []]

    mine = who.details(traveler, account)
    out = {
        "food": {
            "dietary_restrictions": tagged(food.get("dietary_restrictions"), diet_l),
            # Labels, as before 5.0 (the apps read this); likes are additive.
            "avoid_cuisines": [cuisines.label(k) for k in food.get("cuisine_dislikes") or []],
            "liked_cuisines": [cuisines.label(k) for k in food.get("cuisine_likes") or []],
            "allergies": food.get("allergies") or "",
            "prefer_local_food": bool(food.get("prefer_local")),
            "budget_ceiling": {"tier": budget,
                               "label": dict(DISCOVERY_BUDGET).get(budget, "No limit")},
        },
        "drink": {"interests": tagged(drink.get("interests"), drink_l)},
        "activity": {"interests": tagged(effective_activities(activity.get("interests")), act_l),
                     # every interest ticked: the generic mix, like none
                     "all_interests": bool(activity.get("interests"))
                     and not effective_activities(activity.get("interests"))},
        "practical": {"mobility": {"key": mob,
                                   "label": dict(DISCOVERY_MOBILITY).get(mob, mob)}},
        "travel": {"nationality": mine.nationality, "base_currency": mine.base_currency},
        "notes": (v.get("notes") or "").strip(),
        "not_my_thing": hidden_dislikes(session, user_id),
        # D-294: why it is empty, when another account kept the saved one.
        "notice": who.notice(traveler, account, "preferences"),
    }
    out["blank"] = row is None or not any([
        food.get("dietary_restrictions"), food.get("cuisine_dislikes"),
        food.get("cuisine_likes"), food.get("allergies"), food.get("prefer_local"), budget,
        drink.get("interests"),
        effective_activities(activity.get("interests")), mob != "no_limits", out["notes"]])
    out["how_to_use"] = (
        "Constraint-first: every recommendation must fit the dietary restrictions; "
        "never recommend the avoided cuisines, and include some of the liked ones; "
        "with `prefer_local_food` true, lead with the destination's own dishes and "
        "the places locals rate, even when that cuisine is on the avoid list; "
        "stay at or under the budget ceiling "
        "(1–4, $–$$$$; 0 = no limit); flag — don't exclude — anything that may "
        "involve a listed allergen. Interests ADD places (breweries, museums, …) on "
        "top of the usual mix; they never narrow it (`all_interests` true means "
        "every activity was ticked: use the usual mix). Respect mobility for activities. "
        "`notes` is the person in their own words — likes, dislikes, past "
        "favourites; follow it like the rest. `not_my_thing` lists places and "
        "events they hid as not their thing: don't suggest those again, and steer "
        "away from similar ones. If `blank` is true, ask the person what they like "
        "and want to avoid before researching. Never infer tastes from nationality.")
    return out


def _discovery_form_ctx(request: Request, session: Session,
                        saved: bool = False) -> dict:
    from app.acting import acting_for
    acting = acting_for(session, request)           # self, or someone they look after
    trav, owner = acting.traveler, acting.owner_mode
    # D-289: another account's own words are shown to nobody else, so whoever
    # looks after the traveller, or is linked to them now, starts from an empty form.
    account = acting.account
    row = _discovery_profile_row(session, trav, owner, account=account)
    d = _discovery_default()
    v = {**d, **((row.values if row else None) or {})}
    food = {**d["food"], **(v.get("food") or {})}
    drink = {**d["drink"], **(v.get("drink") or {})}
    activity = {**d["activity"], **(v.get("activity") or {})}
    practical = {**d["practical"], **(v.get("practical") or {})}
    from discover import cuisines
    diet = set(food.get("dietary_restrictions") or [])
    drinks = set(drink.get("interests") or [])
    # A new profile starts with every activity ticked, which searches the usual
    # mix (effective_activities); drinks start unticked (YONDER-328).
    acts = set(activity.get("interests") or []) if row else set(_ACTIVITY_KEYS)
    likes, dislikes = set(food.get("cuisine_likes") or []), set(food.get("cuisine_dislikes") or [])
    cuisine_groups = [{"key": g["key"], "label": g["label"], "cuisines": [
        {"key": c["key"], "label": c["label"],
         "pref": "like" if c["key"] in likes else "dislike" if c["key"] in dislikes
         else "neutral"} for c in g["cuisines"]]} for g in cuisines.groups()]
    budget = food.get("budget_ceiling") or 0
    mob = practical.get("mobility") or "no_limits"
    return {
        "request": request, "saved": saved, "acting": acting,
        "no_traveller": trav is None and not owner,
        "anothers": who.notice(trav, account, "preferences"),
        "dietary": [{"value": k, "label": t, "checked": k in diet}
                    for k, t in DISCOVERY_DIETARY],
        "cuisine_groups": cuisine_groups,
        "cuisine_likes_text": ", ".join(cuisines.label(k) for k in food.get("cuisine_likes") or []),
        "cuisine_dislikes_text": ", ".join(cuisines.label(k)
                                           for k in food.get("cuisine_dislikes") or []),
        "allergies": food.get("allergies") or "",
        "prefer_local_food": bool(food.get("prefer_local")),
        "budget_opts": [{"value": k, "label": t, "checked": k == budget}
                        for k, t in DISCOVERY_BUDGET],
        "drinks": [{"value": k, "label": t, "checked": k in drinks}
                   for k, t in DISCOVERY_DRINKS],
        "activities": [{"value": k, "label": t, "checked": k in acts}
                       for k, t in DISCOVERY_ACTIVITIES],
        "mobility_opts": [{"value": k, "label": t, "selected": k == mob}
                          for k, t in DISCOVERY_MOBILITY],
        "notes": v.get("notes") or "",
    }


@router.get("/settings/discovery-profile", response_class=HTMLResponse)
def edit_discovery_profile(request: Request, session: Session = Depends(get_session)):
    """The Discovery Profile editor (D-89) — peer of the Packing Profile page,
    linked from the Administer nav. Constraint-first preferences that shape what
    the food/activity resolvers search for. 2-segment static path so `/{trip_id}`
    doesn't capture it."""
    return templates.TemplateResponse(request, "discovery_profile.html",
                                      _discovery_form_ctx(request, session))


@router.post("/settings/discovery-profile", response_class=HTMLResponse)
def save_discovery_profile(request: Request, form: FormData = Depends(form_data),
                           dietary_restrictions: list[str] = Form(default=[]),
                           allergies: str = Form(""),
                           prefer_local_food: str = Form(""),
                           budget_ceiling: str = Form("0"),
                           drink_interests: list[str] = Form(default=[]),
                           activity_interests: list[str] = Form(default=[]),
                           mobility: str = Form("no_limits"),
                           notes: str = Form(""),
                           session: Session = Depends(get_session)):
    # Cuisines are one radio group each (cuisine:<key> = like | neutral |
    # dislike; YONDER-328).
    prefs = {k[8:]: str(v) for k, v in form.multi_items() if k.startswith("cuisine:")}
    values = discovery_values(
        dietary=dietary_restrictions, allergies=allergies,
        prefer_local=bool(prefer_local_food), budget=budget_ceiling,
        likes=[k for k, v in prefs.items() if v == "like"],
        dislikes=[k for k, v in prefs.items() if v == "dislike"],
        drinks=drink_interests, activities=activity_interests,
        mobility=mobility, notes=notes)
    from app.acting import acting_for
    acting = acting_for(session, request, write=True)
    trav, owner = acting.traveler, acting.owner_mode
    if trav is None and not owner:   # signed in, no traveller: nowhere to keep it
        return templates.TemplateResponse(request, "discovery_profile.html",
                                          _discovery_form_ctx(request, session))
    save_discovery_values(session, trav, values, account=acting.account)
    session.commit()
    return templates.TemplateResponse(request, "discovery_profile.html",
                                      _discovery_form_ctx(request, session, saved=True))


def discovery_values(*, dietary=(), allergies="", prefer_local=False, budget=0,
                     likes=(), dislikes=(), drinks=(), activities=(),
                     mobility="no_limits", notes="") -> dict:
    """The stored discovery profile from what someone chose — the web form and
    the API (YONDER-408) both build it here, so they save exactly the same way.

    Interests are closed vocabularies (they map to query templates), so they are
    filtered to known keys and the blob stays clean. Dietary allows custom
    strings (D-93), so it is not filtered. Cuisines are discover/cuisines.py
    keys. A bad budget or mobility falls back to "no limit"."""
    from discover import cuisines
    try:
        tier = int(budget)
    except (TypeError, ValueError):
        tier = 0
    if tier not in (0, 1, 2, 3, 4):
        tier = 0
    drinks_ok = {k for k, _ in DISCOVERY_DRINKS}
    mob_ok = {k for k, _ in DISCOVERY_MOBILITY}
    return {
        "food": {
            "dietary_restrictions": [str(d).strip() for d in dietary or () if str(d).strip()],
            "cuisine_dislikes": cuisines.keys_only(dislikes),
            "cuisine_likes": cuisines.keys_only(likes),
            "allergies": str(allergies or "").strip(),
            "budget_ceiling": tier,
            # Try the destination's own food, past the dislikes (YONDER-328).
            "prefer_local": bool(prefer_local),
        },
        "drink": {"interests": [x for x in drinks or () if x in drinks_ok]},
        "activity": {"interests": [x for x in activities or () if x in _ACTIVITY_KEYS]},
        "practical": {"mobility": mobility if mobility in mob_ok else "no_limits"},
        "notes": str(notes or "").strip()[:DISCOVERY_NOTES_MAX],   # for agents (4.5)
    }


def save_discovery_values(session: Session, traveler: TravelerIdentity | None,
                          values: dict, *, account) -> DiscoveryProfile:
    """Write ONE person's discovery profile (D-95). The caller has already
    decided whose it is: the web from `acting_for`, the API from the signed-in
    user's own traveller only (D-211). `account` is whose words these are: the
    signed-in person's id for their own, None for anyone entering it for someone
    else (D-289), who.ANYONE with sign-in off, which is the web's alone. Doesn't
    commit."""
    tid = traveler.id if traveler else None
    who.start_over(session, traveler, account, "preferences")
    row = _stored_discovery_row(session, traveler, account is who.ANYONE)
    if row is None:
        row = DiscoveryProfile(traveler_id=tid, values=values)
        session.add(row)
    else:
        row.traveler_id = tid        # claims a pre-4.1 unassigned row for self
        row.values = values
    who.profile_saved(session, tid, account)          # D-289: whose words these are now
    return row


def discovery_editor(session: Session, traveler: TravelerIdentity | None,
                     account: str | None) -> dict:
    """ONE person's discovery profile as an editor sees it (YONDER-408): the
    stored keys, unlabelled and lossless, so an app can show the form and send
    the same values back, plus every choice it can offer. The labelled
    `discovery_profile_public` is for agents and isn't safe to round-trip
    (cuisines come back as labels; "every activity" reads as none). `account` is
    the signed-in person's id: another account's profile isn't shown (D-289),
    and `notice` says so."""
    from discover import cuisines
    row = _discovery_profile_row(session, traveler, account=account)
    d = _discovery_default()
    v = {**d, **((row.values if row else None) or {})}
    food = {**d["food"], **(v.get("food") or {})}
    activity = {**d["activity"], **(v.get("activity") or {})}
    return {
        "exists": row is not None,
        "notice": who.notice(traveler, account, "preferences"),
        "values": {
            "food": {
                "dietary_restrictions": list(food.get("dietary_restrictions") or []),
                "cuisine_likes": list(food.get("cuisine_likes") or []),
                "cuisine_dislikes": list(food.get("cuisine_dislikes") or []),
                "allergies": food.get("allergies") or "",
                "budget_ceiling": food.get("budget_ceiling") or 0,
                "prefer_local": bool(food.get("prefer_local")),
            },
            "drink": {"interests": list((v.get("drink") or {}).get("interests") or [])},
            # As the web form: a new profile starts with every activity ticked,
            # which searches the usual mix (YONDER-328).
            "activity": {"interests": (list(activity.get("interests") or []) if row
                                       else [k for k, _ in DISCOVERY_ACTIVITIES])},
            "practical": {"mobility": ((v.get("practical") or {}).get("mobility")
                                       or "no_limits")},
            "notes": v.get("notes") or "",
        },
        "options": {
            "dietary": [{"key": k, "label": t} for k, t in DISCOVERY_DIETARY],
            "dietary_custom": True,            # D-93: other restrictions as free text
            "cuisine_groups": [{"key": g["key"], "label": g["label"], "cuisines": [
                {"key": c["key"], "label": c["label"]} for c in g["cuisines"]]}
                for g in cuisines.groups()],
            "drinks": [{"key": k, "label": t} for k, t in DISCOVERY_DRINKS],
            "activities": [{"key": k, "label": t} for k, t in DISCOVERY_ACTIVITIES],
            "budget": [{"tier": k, "label": t} for k, t in DISCOVERY_BUDGET],
            "mobility": [{"key": k, "label": t} for k, t in DISCOVERY_MOBILITY],
            "notes_max": DISCOVERY_NOTES_MAX,
        },
    }


@router.get("/{trip_id}/edit", response_class=HTMLResponse)
def edit_trip(trip_id: str, request: Request, next: str = "",
              session: Session = Depends(get_session)):
    trip = scope.trip_or_none(session, request, trip_id)
    if trip is None:
        return HTMLResponse("", status_code=404)
    return templates.TemplateResponse(request, "_trip_modal.html", {
        "request": request, "mode": "edit", "title": "Edit trip",
        "action": f"/trips/{trip.id}", "next": next or f"/trips/{trip.id}",
        "show_al": _show_al_field(session, request),
        "form": {"name": trip.name, "start": trip.start_date or "",
                 "end": trip.end_date or "", "notes": trip.notes or "",
                 "collection_id": trip.adventurelog_collection_id or "",
                 "theme": trip.theme or ""},
        **_theme_choice(session, trip, request),
        "error": None})


def _theme_choice(session: Session, trip: Trip, request: Request) -> dict:
    """The edit form's Theme field (D-259): every theme, and the proposal's name.
    Asking for a missing or stale proposal starts it in the background."""
    from app import themes, trip_themes
    if scope.can_edit_trip(session, scope.user_of(request), trip):     # else it's only looked at
        trip_themes.ensure(session, trip, getattr(scope.user_of(request), "id", None))
    names = {t["id"]: t["name"] for t in themes.picker()}
    return {"theme_options": themes.picker(),
            "suggestion": names.get(trip.theme_suggestion or "")}


# ----------------------------------------------------------------- trip writes

def _save_trip_fields(trip: Trip, name: str, start: str, end: str, notes: str,
                      collection_id: str | None = None):
    trip.name = name.strip()
    trip.start_date = start.strip() or None
    trip.end_date = end.strip() or None
    trip.notes = notes.strip() or None
    if collection_id is not None:       # None: the form didn't show the field
        trip.adventurelog_collection_id = collection_id.strip() or None


@router.post("", response_class=HTMLResponse)
def create_trip(request: Request, name: str = Form(""), start: str = Form(""),
                end: str = Form(""), notes: str = Form(""),
                adventurelog_collection_id: str | None = Form(None),
                next: str = Form("/trips"),
                session: Session = Depends(get_session)):
    if not name.strip():
        return templates.TemplateResponse(request, "_trip_modal.html", {
            "request": request, "mode": "create", "title": "New trip",
            "action": "/trips", "next": next,
            "show_al": adventurelog_collection_id is not None,
            "form": {"name": name, "start": start, "end": end, "notes": notes,
                     "collection_id": adventurelog_collection_id or ""},
            "error": "A trip needs a name."})
    trip = Trip(source="manual")
    # Phase 2 (D-121): a hand-made trip is owned by its creator. NULL when auth
    # is off (no user) — an open trip, consistent with pre-4.0 behaviour.
    _u = scope.user_of(request)
    trip.owner_id = _u.id if _u else None
    _save_trip_fields(trip, name, start, end, notes, adventurelog_collection_id)
    session.add(trip)
    session.flush()                       # need trip.id for the self-traveller link
    _link_creator(session, trip.id, _u)   # §11.2: you're on your own trip
    session.commit()
    from app import household_sharing
    household_sharing.share_new(session, trip)            # if they chose to (D-300)
    _recheck_waiting(session, trip, _u)
    return _redirect("/trips")


@router.post("/{trip_id}", response_class=HTMLResponse)
def update_trip(trip_id: str, request: Request, name: str = Form(""),
                start: str = Form(""), end: str = Form(""), notes: str = Form(""),
                adventurelog_collection_id: str | None = Form(None),
                theme: str | None = Form(None),
                next: str = Form(""), session: Session = Depends(get_session)):
    trip = scope.trip_or_none(session, request, trip_id)
    if trip is None:
        return HTMLResponse("", status_code=404)
    from app.authn_routes import _safe_next
    dest = _safe_next(next) if next else f"/trips/{trip.id}"      # local paths only
    if not name.strip():
        return templates.TemplateResponse(request, "_trip_modal.html", {
            "request": request, "mode": "edit", "title": "Edit trip",
            "action": f"/trips/{trip.id}", "next": dest,
            "show_al": adventurelog_collection_id is not None,
            "form": {"name": name, "start": start, "end": end, "notes": notes,
                     "collection_id": adventurelog_collection_id or "",
                     "theme": theme or ""},
            **(_theme_choice(session, trip, request) if theme is not None else {}),
            "error": "A trip needs a name."})
    dates_before = (trip.start_date, trip.end_date)
    _save_trip_fields(trip, name, start, end, notes, adventurelog_collection_id)
    if theme is not None:                 # D-259: the form's Theme field
        from app import themes, trip_themes
        trip.theme = theme if themes.is_known(theme) else None
        trip_themes.forget()
    session.commit()
    if (trip.start_date, trip.end_date) != dates_before:
        _recheck_waiting(session, trip, scope.user_of(request))
    return _redirect(dest)


def _recheck_waiting(session: Session, trip: Trip, user) -> None:
    """A new or re-dated trip may be the one a waiting capture needs
    (YONDER-222). Best-effort: the trip is already saved, so a resolver
    failure here is logged, never shown as a failed save."""
    from app.review.service import recheck_for_trip
    try:
        recheck_for_trip(session, trip, user)
    except Exception:
        session.rollback()
        log.warning("re-checking captures for trip %s failed", trip.id, exc_info=True)


@router.post("/{trip_id}/delete", response_class=HTMLResponse)
def delete_trip(trip_id: str, request: Request, session: Session = Depends(get_session)):
    trip = scope.trip_or_none(session, request, trip_id)
    if trip is not None:
        # Only the owner deletes (an admin for an ownerless trip, D-211); a
        # traveller can edit the trip but not remove it for everyone.
        if not scope.can_manage_trip(session, scope.user_of(request), trip):
            raise HTTPException(status_code=403,
                                detail="only the trip's owner can delete it")
        # Everything that only exists for this trip goes with it; captures and
        # journal entries are kept and unlinked (app/trips/purge.py).
        from app.trips.purge import purge_trip
        purge_trip(session, trip)
        session.commit()
    return _redirect("/trips")


# ----------------------------------------------------------------- cancel (D-269)
# SPEC-8 §19.2. Called off, not deleted: everything on the trip stays. Only the
# trip's owner (an admin for an ownerless trip), as for delete, because it
# changes the trip for everyone on it. The reason arrives like an item's.

def _manage_trip(session: Session, request: Request, trip_id: str) -> Trip:
    trip = scope.trip_or_none(session, request, trip_id)
    if trip is None:
        raise HTTPException(404, "trip not found")
    if not scope.can_manage_trip(session, scope.user_of(request), trip):
        raise HTTPException(403, "only the trip's owner can cancel or restore it")
    return trip


async def _reason_of(request: Request) -> str | None:
    typed = request.headers.get("HX-Prompt")
    if typed is None:
        try:
            typed = (await request.form()).get("reason")
        except Exception:                       # no body: no reason
            typed = None
    return proposals.clean_reason(typed)


@router.post("/{trip_id}/cancel", response_class=HTMLResponse)
def cancel_trip_route(trip_id: str, request: Request,
                      reason: str | None = Depends(_reason_of),
                      session: Session = Depends(get_session)):
    from app.trips import cancelling
    trip = _manage_trip(session, request, trip_id)
    cancelling.cancel_trip(trip, by=_user_id(request), reason=reason)
    session.commit()
    return _redirect(f"/trips/{trip_id}")


@router.post("/{trip_id}/restore", response_class=HTMLResponse)
def restore_trip_route(trip_id: str, request: Request,
                       session: Session = Depends(get_session)):
    from app.trips import cancelling
    trip = _manage_trip(session, request, trip_id)
    cancelling.restore_trip(trip)
    session.commit()
    return _redirect(f"/trips/{trip_id}")


def _travelers_section(request: Request, session: Session, trip_id: str) -> HTMLResponse:
    return templates.TemplateResponse(
        request, "_travelers_section.html",
        {"request": request, **_travelers_context(session, trip_id, scope.user_of(request))})


@router.post("/{trip_id}/travelers", response_class=HTMLResponse)
def add_traveler(trip_id: str, request: Request, traveler_id: str = Form(""),
                 session: Session = Depends(get_session)):
    """Add an existing TravelerIdentity to the trip roster as a companion (the
    `self` traveller auto-links on creation). Idempotent — a duplicate add is a
    no-op — and swaps just the Who's-traveling section."""
    trip = scope.trip_or_none(session, request, trip_id)
    if trip is None:
        return HTMLResponse("", status_code=404)
    try:
        tid = int(traveler_id)
    except (TypeError, ValueError):
        tid = 0
    ident = session.get(TravelerIdentity, tid) if tid else None
    visible = scope.visible_traveler_ids(session, scope.user_of(request))
    if ident is not None and visible is not None and ident.id not in visible:
        ident = None                       # someone else's person (D-265)
    # D-289: an assistant's token can't say yes for the person whose it is.
    by = scope.user_of(request) if authn.by_own_hand(request) else None
    if ident is not None and who.add_to_roster(session, trip_id, ident, by=by):
        session.commit()
    return _travelers_section(request, session, trip_id)


@router.post("/{trip_id}/travelers/new", response_class=HTMLResponse)
def add_guest(trip_id: str, request: Request, name: str = Form(""),
              session: Session = Depends(get_session)):
    """Quick-add a generic guest by name — mint a minimal TravelerIdentity
    (kind=guest, no profile, no nationality) and link it as a companion (§11.2's
    "+ Add new"). A guest needs no Discovery/Packing profile; those tables are
    optional and hang off the identity later if ever wanted (D-94). Reuses an
    existing identity of the same name among your own people (D-265) rather
    than duplicating it. Blank name is a no-op."""
    trip = scope.trip_or_none(session, request, trip_id)
    if trip is None:
        return HTMLResponse("", status_code=404)
    me = scope.user_of(request)
    by = me if authn.by_own_hand(request) else None                 # D-289
    if who.quick_add_guest(session, trip_id, name, me, by=by) is not None:
        session.commit()
    return _travelers_section(request, session, trip_id)


@router.post("/{trip_id}/travelers/{traveler_id}/let-in", response_class=HTMLResponse)
def let_traveler_in(trip_id: str, traveler_id: int, request: Request, user_id: str = Form(""),
                    session: Session = Depends(get_session)):
    """The trip's owner agrees that this traveller's new account sees and edits
    the trip (SPEC-16 §6, D-199). `user_id` is the account they were shown: if
    another one is linked by now, nothing opens."""
    trip = scope.trip_or_none(session, request, trip_id)
    if trip is None:
        return HTMLResponse("", status_code=404)
    if not scope.can_share_trip(scope.user_of(request), trip):
        raise HTTPException(status_code=403, detail="only the trip's owner can do this")
    if who.let_in(session, trip_id, traveler_id, user_id):
        session.commit()
    return _travelers_section(request, session, trip_id)


@router.post("/{trip_id}/travelers/{traveler_id}/remove", response_class=HTMLResponse)
def remove_traveler(trip_id: str, traveler_id: int, request: Request,
                    session: Session = Depends(get_session)):
    """Drop a traveller from the trip roster. Swaps just the section. Needs edit
    access to the trip, like adding one (YONDER-293: it had no check at all)."""
    if scope.trip_or_none(session, request, trip_id) is None:
        return HTMLResponse("", status_code=404)
    if who.remove_from_roster(session, trip_id, traveler_id):
        session.commit()
    return _travelers_section(request, session, trip_id)


@router.post("/{trip_id}/my-preferences", response_class=HTMLResponse)
def answer_my_preferences(trip_id: str, request: Request, include: str = Form(""),
                          next: str = Form(""), session: Session = Depends(get_session)):
    """The person's own answer to "count my preferences on this trip?" (D-289).
    It takes no traveller: an owner, a household manager or an admin can only
    ever answer for themself, and an assistant's token can't. From Home, back to
    Home."""
    if not authn.by_own_hand(request):
        return HTMLResponse("", status_code=403)
    trip = scope.trip_or_none(session, request, trip_id)
    if trip is None or include not in ("yes", "no") or not who.answer(
            session, trip_id, scope.user_of(request), include == "yes"):
        return HTMLResponse("", status_code=404)
    session.commit()
    return RedirectResponse("/" if next == "/" else f"/trips/{trip.id}#travellers",
                            status_code=303)


def preference_questions(session: Session, user, trips: list[Trip]) -> list[dict]:
    """Home's question (D-289), for each trip still ahead that this person
    hasn't answered on. A trip that is over or cancelled asks only on its page."""
    from discover.runner import trip_has_ended
    waiting = who.unanswered_trips(session, _traveler_of(session, user))
    return [{"trip_id": t.id, "trip_name": t.name,
             "when": " – ".join(fmt_date(d) for d in (t.start_date, t.end_date) if d)}
            for t in sorted(trips, key=lambda t: (t.start_date or "9999", t.name or ""))
            if t.id in waiting and t.cancelled_at is None and not trip_has_ended(t)]


_NOT_CONNECTED = ("Connect your AdventureLog first (Settings → Connections).")


def _push_msg(text: str) -> HTMLResponse:
    """Inline failure notice swapped next to the Push button (a success answers
    with an HX-Redirect that reloads the detail showing the new link). Escaped:
    the text can carry an error from the person's AdventureLog server."""
    from html import escape
    return HTMLResponse(f'<span class="bp-push-err">{escape(text)}</span>')


def _push_failed(ex: Exception) -> HTMLResponse:
    """A failed AdventureLog request. The exception can quote the server's URL
    and response body, so it's logged by type only and the person gets a plain
    notice (CodeQL py/stack-trace-exposure)."""
    log.warning("AdventureLog push failed: %s", type(ex).__name__)
    return _push_msg("AdventureLog request failed. Check that it's running and "
                     "the connection in Settings → Connections still works.")


# Every Yonder activity type becomes a Transportation, except lodging (its own
# AdventureLog object) and tour/event/dining/note, which fall through to a
# Note — AdventureLog has no generic "activity" object to hold those.
_AL_TRANSPORT_TYPE = {
    "flight": "plane", "train": "train", "drive": "car", "taxi": "car",
    "carRental": "car", "cruise": "boat",
}


def _al_iso(value: str | None) -> str | None:
    """A stored `when`/`endWhen` value (bare "YYYY-MM-DD" or datetime-local
    "YYYY-MM-DDTHH:MM") as AdventureLog's explicit-UTC ISO string.

    TripActivity carries no per-activity timezone (RULE D-06's naive-time
    guard doesn't apply here — there's no source document to hold a zone), so
    — consistent with the rest of the adapter layer (D-06's Photon-adjacent
    convention: a naive value is always sent as explicit UTC, never guessed
    at) — this treats the stored value as UTC rather than inventing one."""
    if not value:
        return None
    if len(value) == 10:                                 # "YYYY-MM-DD"
        return f"{value}T00:00:00Z"
    if value.endswith("Z"):
        return value
    return f"{value}:00Z" if len(value) == 16 else f"{value}Z"


def _resolve_coords(place: str | None, airports: dict, photon,
                    cache: dict) -> tuple[float | None, float | None]:
    """Best-effort (lat, lon) for a transportation endpoint.

    `place` is usually an IATA/ICAO code (flight/train) but may be free text
    (a cruise port, a car-rental address) — AirTrail's flown-airport reference
    is checked first (free, exact, already loaded), Photon covers everything
    else, including an airport AirTrail has never seen flown (same fallback
    chain as the home-profile airport lookup in app/review/home.py). `cache`
    is the caller's dict, reused across every activity in one push so the same
    airport isn't geocoded twice."""
    if not place:
        return None, None
    key = place.strip().upper()
    if key in cache:
        return cache[key]
    coords = (None, None)
    airport = airports.get(key)
    if airport is None:
        airport = next((a for a in airports.values()
                        if a.icao and a.icao.upper() == key), None)
    if airport is not None:
        coords = (airport.lat, airport.lon)
    else:
        try:
            looks_like_code = key.isalpha() and len(key) in (3, 4)
            result = photon.geocode_freeform(f"{place} airport" if looks_like_code else place)
        except Exception:
            result = None
        if result is not None:
            coords = (result.lat, result.lon)
    cache[key] = coords
    return coords


# AdventureLog's Lodging.type enum. A free-text lodging type only crosses over
# when it matches one (else omitted, so AL never 400s on an unknown value).
_AL_LODGING_TYPES = {"hotel", "hostel", "resort", "bnb", "campground", "cabin",
                     "apartment", "house", "villa", "motel", "other"}
# Common synonyms → the canonical AL value.
_AL_LODGING_ALIASES = {"airbnb": "bnb", "b&b": "bnb", "bed and breakfast": "bnb",
                       "guesthouse": "hotel", "ryokan": "other", "camping": "campground",
                       "lodge": "cabin", "inn": "hotel", "flat": "apartment"}


def _al_lodging_type(raw: str | None) -> str | None:
    if not raw:
        return None
    key = raw.strip().lower()
    key = _AL_LODGING_ALIASES.get(key, key)
    return key if key in _AL_LODGING_TYPES else None


def _al_body_for_activity(activity: TripActivity, collection_id: str,
                          airports: dict, photon, coord_cache: dict) -> tuple[str, dict]:
    """Map one TripActivity onto the AdventureLog object it becomes.

    Returns (kind, body) where kind is "transportation" | "lodging" | "note" —
    the three create_* methods on AdventureLogClient. Who can see it is not said
    here: the push gives every object its collection's `is_public` (D-301)."""
    v = activity.values or {}
    t = activity_types.get_type(activity.type)
    title = t.title(v) or "Untitled"
    subtitle = t.subtitle(v)
    starts = _al_iso(v.get("when"))
    ends = _al_iso(v.get("endWhen")) or starts
    # AdventureLog's link is a URL field: the Source when it is a link (it may be
    # plain text, e.g. an email subject), else the map link.
    link = next((u for u in (v.get("sourceLink"), v.get("mapLink"))
                 if (u or "").strip().lower().startswith(("http://", "https://"))), None)
    detail_lines = [f"Confirmation: {v['confirmation']}"] if v.get("confirmation") else []
    if v.get("notes"):
        detail_lines.append(v["notes"])
    description = "\n\n".join(detail_lines) or None

    if activity.type in _AL_TRANSPORT_TYPE:
        name = f"{title} – {subtitle}" if subtitle else title
        origin = v.get("from") or v.get("pickupLocation") or v.get("departurePort")
        dest = v.get("to") or v.get("dropoffLocation") or v.get("arrivalPort")
        # Stored coordinates first (app/trips/geo.py); look up only what's missing.
        stored = {p["role"]: (p["lat"], p["lon"])
                  for p in ((activity.geo or {}).get("points") or [])}
        origin_lat, origin_lon = stored.get("from") or _resolve_coords(
            origin, airports, photon, coord_cache)
        dest_lat, dest_lon = stored.get("to") or _resolve_coords(
            dest, airports, photon, coord_cache)
        body = {
            "type": _AL_TRANSPORT_TYPE[activity.type], "name": name,
            "date": starts, "end_date": ends,
            "from_location": origin, "to_location": dest,
            "start_code": v.get("from"), "end_code": v.get("to"),
            "origin_latitude": origin_lat, "origin_longitude": origin_lon,
            "destination_latitude": dest_lat, "destination_longitude": dest_lon,
            "link": link, "description": description,
            "collection": collection_id,
        }
        if activity.type == "flight":
            body["flight_number"] = v.get("flightNumber")
        return "transportation", {k: v for k, v in body.items() if v is not None}

    if activity.type == "lodging":
        place = next((p for p in ((activity.geo or {}).get("points") or [])
                      if p.get("role") == "place"), {})
        body = {
            "name": v.get("name") or title, "check_in": starts, "check_out": ends,
            "latitude": place.get("lat"), "longitude": place.get("lon"),
            "location": v.get("address"), "reservation_number": v.get("confirmation"),
            "link": link, "description": v.get("notes") or None,
            "type": _al_lodging_type(v.get("type")),
            "collection": collection_id,
        }
        return "lodging", {k: v for k, v in body.items() if v is not None}

    content = "\n\n".join(p for p in (subtitle, v.get("text"), description) if p) or None
    body = {
        "name": title, "content": content, "links": [link] if link else None,
        "date": (v.get("when") or "")[:10] or None,
        "collection": collection_id,
    }
    return "note", {k: v for k, v in body.items() if v is not None}


@router.post("/{trip_id}/push-adventurelog", response_class=HTMLResponse)
def push_adventurelog(trip_id: str, request: Request, public: str = Form(""),
                      session: Session = Depends(get_session)):
    """Create an AdventureLog collection from this trip and link it — the
    collection ONLY, empty. Pushing the trip's activities and discovery findings
    into it is done afterwards from the managed sync page (/adventurelog), which
    deduplicates against what's already there. (Before 3.8 this route also did a
    one-shot activity push; that moved to the sync page so even the first push is
    selective and dup-safe.)

    Private unless the person ticks "Make it public" (D-301): what goes into it
    holds dates, addresses and booking references. Idempotent on the collection itself: a trip already linked is
    left alone — we never create a second collection for the same trip."""
    trip = scope.trip_or_none(session, request, trip_id)
    if trip is None:
        return HTMLResponse("", status_code=404)
    if trip.adventurelog_collection_id:
        return _redirect(f"/trips/{trip_id}")           # already linked
    client = _adventurelog(session, request)
    if client is None:
        return _push_msg(_NOT_CONNECTED)
    if not (trip.start_date and trip.end_date):
        return _push_msg("Add a start and end date first — AdventureLog needs both.")
    try:
        status, parsed, raw = client.create_collection(
            trip.name, trip.start_date, trip.end_date, is_public=public == "1")
    except Exception as ex:                              # network/adapter error
        return _push_failed(ex)
    if status >= 400 or not isinstance(parsed, dict) or not parsed.get("id"):
        return _push_msg(f"AdventureLog rejected the collection (HTTP {status}).")
    collection_id = str(parsed["id"])
    trip.adventurelog_collection_id = collection_id
    trip.source = trip.source or "manual"
    session.commit()
    return _redirect(f"/trips/{trip_id}")


# ------------------------------------------------- AdventureLog sync (3.8, push/pull)
#
# Ownership markers, embedded in an object's description (transport/lodging) or
# content (note), let a re-push MATCH what Yonder already wrote instead of
# duplicating it (AdventureLog has no server-side dedup). A finding keys on its
# topic+place; an activity keys on its stable id. The two prefixes also keep a
# Yonder-pushed note distinct from a trip-prep-skill note for the same topic.
_MARKER_RE = re.compile(r"<!--\s*(yonder:[^\s>]+)\s*-->")
# AdventureLog transport enum → the Yonder Timeline type, for PULL. Lossy on the
# way back ("car" was drive OR carRental on push) — car defaults to drive.
_AL_TO_YONDER_TRANSPORT = {"plane": "flight", "train": "train", "car": "drive",
                           "boat": "cruise", "bus": "drive", "bike": "drive",
                           "walking": "drive", "other": "drive"}


def _activity_marker(activity_id: str) -> str:
    return f"yonder:activity:{activity_id}"


def _discovery_marker(topic: str, place_key: str) -> str:
    return f"yonder:discovery:{topic}:{place_key}"


def _activity_target_kind(atype: str) -> str:
    """The AdventureLog object a Yonder activity type becomes."""
    if atype in _AL_TRANSPORT_TYPE:
        return "transportation"
    if atype == "lodging":
        return "lodging"
    return "note"


def _inject_marker(kind: str, body: dict, marker: str) -> dict:
    """Stamp the ownership marker into the object's text field so a later push can
    find it. Notes carry it in `content`, transport/lodging in `description`."""
    field = "content" if kind == "note" else "description"
    existing = (body.get(field) or "").strip()
    body[field] = f"{existing}\n\n<!-- {marker} -->".strip() if existing \
        else f"<!-- {marker} -->"
    return body


def _finding_note_body(finding: DiscoveryFinding, collection_id: str) -> dict:
    """One discovery finding → an AdventureLog Note body (SPEC-3.2 §8)."""
    name = f"{TOPIC_LABELS.get(finding.topic, finding.topic)} — {finding.place_key}"
    return {"name": name, "content": finding.body_md or "",
            "collection": collection_id}


def _al_collection(client, collection_id: str) -> dict:
    """The collection as AdventureLog has it now, {} when it can't be read."""
    try:
        status, data, raw = client.get_collection(collection_id)
    except Exception:
        return {}
    return data if status < 400 and isinstance(data, dict) else {}


def _al_is_public(data: dict) -> bool:
    """Asked of AdventureLog each time, where the person can change it. Private when it
    doesn't say (D-301)."""
    return data.get("is_public") is True


def _al_collection_index(data: dict) -> dict:
    """Scan the collection's embedded objects for Yonder ownership markers →
    {marker: {"kind", "id", "name"}}. The basis for dedup on push."""
    idx: dict[str, dict] = {}
    for arr_key, kind, field in (("transportations", "transportation", "description"),
                                 ("lodging", "lodging", "description"),
                                 ("notes", "note", "content")):
        for rec in (data.get(arr_key) or []):
            if not isinstance(rec, dict):
                continue
            m = _MARKER_RE.search(rec.get(field) or "")
            if m:
                idx[m.group(1)] = {"kind": kind, "id": str(rec.get("id")),
                                   "name": rec.get("name") or ""}
    return idx


def _from_al_iso(value: str | None) -> str:
    """AdventureLog explicit-UTC ISO → the Yonder `when` shape ("YYYY-MM-DD" or
    "YYYY-MM-DDTHH:MM"), dropping a midnight time."""
    if not value:
        return ""
    v = value.replace("Z", "")
    if "T" not in v:
        return v[:10]
    date_p, time_p = v[:10], v[11:16]
    return date_p if time_p in ("", "00:00") else f"{date_p}T{time_p}"


def _al_link_values(link: str | None) -> dict:
    """An AdventureLog record's link lands in the Map field when it is a Maps
    link (so it drives the Map button), else in Source."""
    link = (link or "").strip()
    if not link:
        return {}
    return {"mapLink": link} if activity_types._is_maps_url(link) else {"sourceLink": link}


def _al_record_to_activity(rec: dict, kind: str, trip_id: str) -> TripActivity:
    """Map an AdventureLog transportation/lodging record onto a Yonder TripActivity
    (a Timeline item). Notes have no Timeline equivalent and are never pulled."""
    def _clean(text):
        return _MARKER_RE.sub("", text or "").strip()
    if kind == "transportation":
        ytype = _AL_TO_YONDER_TRANSPORT.get((rec.get("type") or "").lower(), "drive")
        values = {"from": rec.get("start_code") or rec.get("from_location") or "",
                  "to": rec.get("end_code") or rec.get("to_location") or "",
                  "when": _from_al_iso(rec.get("date")),
                  "endWhen": _from_al_iso(rec.get("end_date")),
                  "confirmation": rec.get("reservation_number") or "",
                  "notes": _clean(rec.get("description")),
                  **_al_link_values(rec.get("link"))}
        if ytype == "flight" and rec.get("flight_number"):
            values["flightNumber"] = rec["flight_number"]
    else:                                                # lodging
        ytype = "lodging"
        values = {"name": rec.get("name") or "",
                  "when": _from_al_iso(rec.get("check_in")),
                  "endWhen": _from_al_iso(rec.get("check_out")),
                  "address": rec.get("location") or "",
                  "confirmation": rec.get("reservation_number") or "",
                  "type": rec.get("type") or "", "notes": _clean(rec.get("description")),
                  **_al_link_values(rec.get("link"))}
    values = {k: v for k, v in values.items() if v}
    return TripActivity(trip_id=trip_id, type=ytype, values=values,
                        starts_at=values.get("when") or "")


def _al_airports_photon():
    from resolve import airports as airports_mod
    return airports_mod.reference(), _photon(), {}      # Run·dere's own table (D-147)


def _al_sync_ctx(session: Session, trip: Trip, client, uid: str | None = None,
                 public_url: str | None = None) -> dict:
    """Everything the sync page renders: pushable Yonder items (with a per-item
    'already there?' flag) and pullable AdventureLog records."""
    cid = trip.adventurelog_collection_id
    data = _al_collection(client, cid)
    index = _al_collection_index(data)
    push_items = []
    # D-252: only firm items leave Run·dere; a proposal is pushed once locked.
    for a in proposals.counting(session.query(TripActivity)
                                .filter(TripActivity.trip_id == trip.id)
                                .order_by(TripActivity.starts_at).all()):
        t = activity_types.get_type(a.type)
        kind = _activity_target_kind(a.type)
        push_items.append({"id": f"activity:{a.id}", "source": "Timeline",
                           "label": t.title(a.values or {}) or a.type,
                           "kind": kind.title(),
                           "exists": _activity_marker(a.id) in index})
    # Only the viewer's own Discover findings (4.1: Discover is per person).
    for f in (session.query(DiscoveryFinding)
              .filter(DiscoveryFinding.trip_id == trip.id,
                      DiscoveryFinding.user_id == uid).all()):
        push_items.append({"id": f"discovery:{f.id}", "source": "Discovery",
                           "label": f"{TOPIC_LABELS.get(f.topic, f.topic)} — {f.place_key}",
                           "kind": "Note",
                           "exists": _discovery_marker(f.topic, f.place_key) in index})
    pull_rows = []
    for rec in (data.get("transportations") or []):
        pull_rows.append({"id": f"transportation:{rec.get('id')}",
                          "kind": "Transportation", "name": rec.get("name") or "—",
                          "date": (rec.get("date") or "")[:10],
                          "detail": f"{rec.get('from_location') or '?'} → "
                                    f"{rec.get('to_location') or '?'}"})
    for rec in (data.get("lodging") or []):
        pull_rows.append({"id": f"lodging:{rec.get('id')}", "kind": "Lodging",
                          "name": rec.get("name") or "—",
                          "date": (rec.get("check_in") or "")[:10],
                          "detail": rec.get("location") or ""})
    return {"trip": {"id": trip.id, "name": trip.name},
            "push_items": push_items, "pull_rows": pull_rows,
            "is_public": _al_is_public(data), "readable": bool(data),
            "adventurelog_url": _collection_url(cid, public_url)}


@router.get("/{trip_id}/adventurelog", response_class=HTMLResponse)
def adventurelog_sync_page(trip_id: str, request: Request,
                           session: Session = Depends(get_session)):
    trip = scope.trip_or_none(session, request, trip_id)
    if trip is None or not trip.adventurelog_collection_id:
        return _redirect(f"/trips/{trip_id}")
    clients = _al_clients(session, scope.user_of(request))
    client = clients.adventurelog
    if client is None:
        # A page, not a bare string (YONDER-202): the shared layout with the way back.
        return templates.TemplateResponse(
            request, "adventurelog.html",
            {"request": request, "trip": {"id": trip.id, "name": trip.name},
             "not_connected": _NOT_CONNECTED}, status_code=403)
    ctx = {"request": request, **_al_sync_ctx(session, trip, client, _viewer_uid(request),
                                              public_url=clients.public_url)}
    return templates.TemplateResponse(request, "adventurelog.html", ctx)


def _build_push_plan(session, trip, item_ids, collection_id, airports, photon, cache,
                     uid=None):
    """(kind, body, marker, is_note, label) for each selected item, markers stamped."""
    plan = []
    for raw in item_ids:
        source, _, ident = raw.partition(":")
        if source == "activity":
            a = session.get(TripActivity, ident)
            if a is None or a.trip_id != trip.id or not proposals.counts(a):
                continue
            kind, body = _al_body_for_activity(a, collection_id, airports, photon, cache)
            marker = _activity_marker(a.id)
            label = activity_types.get_type(a.type).title(a.values or {}) or a.type
        elif source == "discovery":
            f = session.get(DiscoveryFinding, ident)
            if f is None or f.trip_id != trip.id or f.user_id != uid:
                continue
            kind, body = "note", _finding_note_body(f, collection_id)
            marker = _discovery_marker(f.topic, f.place_key)
            label = f"{TOPIC_LABELS.get(f.topic, f.topic)} — {f.place_key}"
        else:
            continue
        _inject_marker(kind, body, marker)
        plan.append({"kind": kind, "body": body, "marker": marker,
                     "is_note": kind == "note", "label": label})
    return plan


@router.post("/{trip_id}/adventurelog/push", response_class=HTMLResponse)
def adventurelog_push(trip_id: str, request: Request,
                      item_ids: list[str] = Form(default=[]),
                      confirm: str = Form(""),
                      session: Session = Depends(get_session)):
    """Push selected Timeline activities + discovery findings into the collection,
    deduplicated by ownership marker. Transport/lodging update in place silently on
    a match; a Note that matches an existing note needs an explicit confirm (the
    warning panel) before it overwrites."""
    trip = scope.trip_or_none(session, request, trip_id)
    if trip is None or not trip.adventurelog_collection_id:
        return HTMLResponse("", status_code=404)
    client = _adventurelog(session, request)
    if client is None:
        return _push_msg(_NOT_CONNECTED)
    cid = trip.adventurelog_collection_id
    data = _al_collection(client, cid)
    if not data:                          # neither what is there nor who sees it is known
        return _push_msg("AdventureLog didn't return this trip's collection, so nothing was "
                         "pushed. Check that it's still there, then try again.")
    index = _al_collection_index(data)
    airports, photon, cache = _al_airports_photon()
    plan = _build_push_plan(session, trip, item_ids, cid, airports, photon, cache,
                            uid=_viewer_uid(request))
    for p in plan:                        # AdventureLog refuses one that differs from its collection
        p["body"]["is_public"] = _al_is_public(data)

    # Note collisions need confirmation unless already confirmed.
    collisions = [{"label": p["label"], "existing": index[p["marker"]]["name"]}
                  for p in plan if p["is_note"] and p["marker"] in index]
    if collisions and confirm != "1":
        return templates.TemplateResponse(request, "_al_push_confirm.html", {
            "request": request, "trip_id": trip_id, "collisions": collisions,
            "item_ids": item_ids})

    created = updated = failed = 0
    creators = {"transportation": client.create_transportation,
                "lodging": client.create_lodging, "note": client.create_note}
    updaters = {"transportation": client.update_transportation,
                "lodging": client.update_lodging, "note": client.update_note}
    for p in plan:
        hit = index.get(p["marker"])
        try:
            if hit:
                status, parsed, raw = updaters[p["kind"]](hit["id"], p["body"])
            else:
                status, parsed, raw = creators[p["kind"]](p["body"])
            if status >= 400:
                failed += 1
                log.warning("adventurelog-push: %s rejected (HTTP %s): %s",
                            p["kind"], status, raw[:200])
            elif hit:
                updated += 1
            else:
                created += 1
        except Exception:
            failed += 1
            log.exception("adventurelog-push: %s failed for trip %s", p["kind"], trip_id)
    return templates.TemplateResponse(request, "_al_sync_result.html", {
        "request": request, "trip_id": trip_id, "action": "Push",
        "created": created, "updated": updated, "failed": failed,
        "total": len(plan)})


@router.post("/{trip_id}/adventurelog/pull", response_class=HTMLResponse)
def adventurelog_pull(trip_id: str, request: Request,
                      record_ids: list[str] = Form(default=[]),
                      session: Session = Depends(get_session)):
    """Pull selected AdventureLog transport/lodging records into the Yonder
    Timeline as TripActivities. No dedup — Yonder is first-party (owner decision);
    re-pulling a record just adds another Timeline item."""
    trip = scope.trip_or_none(session, request, trip_id)
    if trip is None or not trip.adventurelog_collection_id:
        return HTMLResponse("", status_code=404)
    client = _adventurelog(session, request)
    if client is None:
        return _push_msg(_NOT_CONNECTED)
    try:
        status, data, raw = client.get_collection(trip.adventurelog_collection_id)
    except Exception as ex:
        return _push_failed(ex)
    by_id = {}
    if isinstance(data, dict):
        for rec in (data.get("transportations") or []):
            by_id[f"transportation:{rec.get('id')}"] = ("transportation", rec)
        for rec in (data.get("lodging") or []):
            by_id[f"lodging:{rec.get('id')}"] = ("lodging", rec)
    pulled = 0
    for rid in record_ids:
        hit = by_id.get(rid)
        if hit is None:
            continue
        kind, rec = hit
        session.add(_al_record_to_activity(rec, kind, trip.id))
        pulled += 1
    session.commit()
    return templates.TemplateResponse(request, "_al_sync_result.html", {
        "request": request, "trip_id": trip_id, "action": "Pull",
        "created": pulled, "updated": 0, "failed": 0, "total": len(record_ids)})


# ----------------------------------------------------------------- activities

def _type_or_none(key: str | None) -> "activity_types.ActivityType | None":
    """The activity type the person chose, or None when they haven't chosen one
    yet. D-209: a new activity has no default type (it was Flight), so an empty
    or unknown key is "not chosen", never a silent fallback."""
    t = activity_types.get_type(key) if key else None
    return t if t is not None and t.key == key else None


def _activity_modal_ctx(request: Request, trip_id: str, *, mode: str,
                        action: str, atype: str | None, values: dict,
                        session: Session | None = None,
                        tagged: list[int] | None = None) -> dict:
    t = _type_or_none(atype)
    names = _roster_names(session, trip_id) if session is not None else {}
    # "Who is this for" only appears once the trip has more than one traveller;
    # an untagged activity (everyone) shows every box ticked.
    chosen = set(tagged or []) & set(names) or set(names)
    return {
        "travelers": ([{"id": tid, "name": n, "checked": tid in chosen}
                       for tid, n in sorted(names.items(), key=lambda kv: kv[1].lower())]
                      if len(names) > 1 else []),
        "request": request, "mode": mode,
        "title": "New activity" if mode == "create" else "Edit activity",
        "action": action, "trip_id": trip_id,
        "type": t.key if t else "", "type_options": activity_types.type_options(),
        "fields": _modal_fields(t, values) if t else [],
        # D-209: one Map link field, under the type picker, for every type.
        "map_link": values.get("mapLink", ""),
    }


# ----------------------------------------------------------------- a trip on another server
# SPEC-14 §9. A traveller's change to a linked trip goes to its host, through
# app/linked_edits.py. Each route below that changes an item asks `_through_host` before
# anything else; one that doesn't refuses, because can_edit_trip is False for a copy.

def _through_host(request: Request, session: Session, trip_id: str) -> bool:
    return scope.edits_through_host(session, scope.user_of(request), session.get(Trip, trip_id))


def _linked_form(request: Request, session: Session, trip_id: str, *, activity_id: str | None,
                 kind: str | None, values: dict, tagged: list[int] | None = None,
                 edit_id: str = "", version: str = "", **extra) -> HTMLResponse:
    """The item form on a linked trip. It carries the version it shows and an id of its
    own, so that saving twice changes things once."""
    from app import linked_edits
    path = f"/trips/{trip_id}/activity"
    ctx = _activity_modal_ctx(request, trip_id, mode="edit" if activity_id else "create",
                              action=f"{path}/{activity_id}" if activity_id else path,
                              atype=kind, values=values, session=session, tagged=tagged)
    ctx.update(edit_id=edit_id or linked_edits.new_request(), version=version, **extra)
    return templates.TemplateResponse(request, "_activity_modal.html", ctx)


def _save_through_host(request: Request, session: Session, trip_id: str, form,
                       activity_id: str | None = None) -> HTMLResponse:
    """Save the item form on the host. When that fails the form comes back with everything
    typed in it and the reason; nothing here has changed."""
    from app import linked_edits
    user = scope.user_of(request)
    t = _type_or_none(form.get("activity_kind"))
    tagged = form.getlist("traveler_ids") if "travelers_shown" in form else None
    shown = {"tagged": [int(x) for x in tagged if x.isdigit()] if tagged is not None else None}
    typed = _collect_values(t, form) if t else {"mapLink": (form.get("mapLink") or "").strip()}
    mine = {"edit_id": form.get("edit_id") or "", "version": form.get("version") or ""}
    if t is None:
        return _linked_form(request, session, trip_id, activity_id=activity_id, kind=None,
                            values=typed, type_error="Choose a type for this activity.",
                            **mine, **shown)
    whole = dict.fromkeys((f["key"] for f in t.fields), None) | typed
    # The item as the form was filled in from it, when the copy hasn't moved on since.
    a = session.get(TripActivity, activity_id) if activity_id else None
    opened = dict(a.values or {}) if a is not None and a.type == t.key and mine["version"] and (
        linked_edits.versions(session, session.get(Trip, trip_id)).get(a.id) == mine["version"]
        ) else None
    was_for = _tagged(session, trip_id, _people_of(session, a.id)) if opened is not None else None
    try:
        linked_edits.send(session, user, trip_id, linked_edits.Change(
            action="change" if activity_id else "add", kind=t.key, values=whole, form=True,
            travelers=tagged, version=mine["version"], request_id=mine["edit_id"]), activity_id)
        return _redirect(f"/trips/{trip_id}")
    except linked_edits.NotSaved as why:
        reason, said = why.why, str(why)
    now = None
    session.expire_all()
    if reason in (linked_edits.STALE, linked_edits.REUSED, linked_edits.MISSING):
        mine["edit_id"] = ""                          # what is saved next is another change
        a = session.get(TripActivity, activity_id) if activity_id else None
        if a is not None and a.trip_id == trip_id:
            mine["version"] = linked_edits.versions(session, session.get(Trip, trip_id)).get(
                a.id, "")
            # What they left alone is as it is now, so saving again doesn't undo it.
            if a.type == t.key:
                typed |= {k: (a.values or {}).get(k, "") for k in (f["key"] for f in t.fields)
                          if opened is not None
                          and _typed_text(typed.get(k)) == opened.get(k, "")}
            if opened is not None and _tagged(session, trip_id, shown["tagged"]) == was_for:
                shown["tagged"] = sorted(_tagged(session, trip_id, _people_of(session, a.id)))
            now = _how_it_is_now(session, a, t, typed, shown["tagged"])
            said += _SAVE_AGAIN
        elif activity_id:
            activity_id, mine["version"] = None, ""
            said += " What you typed is still here. Save to add it as a new item."
        else:
            said += " Look on the timeline before you save this again."
    elif reason == linked_edits.UNSURE:
        said += " What you typed is still here, and saving again won't do it twice."
    else:
        said += " What you typed is still here."
    return _linked_form(request, session, trip_id, activity_id=activity_id, kind=t.key,
                        values=typed, save_error=said, now=now, **mine, **shown)


def _people_of(session: Session, activity_id: str) -> list[int]:
    return who.activity_map(session, [activity_id]).get(activity_id) or []


def _tagged(session: Session, trip_id: str, ids: list[int] | None) -> set[int]:
    """The people an item is for. Nobody named means everyone."""
    roster = set(who.roster_ids(session, trip_id))
    return set(ids or ()) & roster or roster


def _typed_text(value) -> str:
    return (value or "").replace("\r\n", "\n")


_SAVE_AGAIN = " What you typed is still here. Save again to put it in place of what's there."


def _how_it_is_now(session: Session, a: TripActivity, t, typed: dict,
                   tagged: list[int] | None) -> list[dict]:
    """What of the item differs from what was typed and ticked, as it is. `tagged`: None
    when the form didn't ask who it is for."""
    values, rows = a.values or {}, []
    if a.type != t.key:
        rows.append({"label": "Type", "value": activity_types.get_type(a.type).label})
    if proposals.is_cancelled(a):
        rows.append({"label": "Cancelled", "value": a.cancel_reason or "yes"})
    for f in activity_types.get_type(a.type).fields:
        if (values.get(f["key"]) or "") != _typed_text(typed.get(f["key"])):
            rows.append({"label": f["label"], "value": values.get(f["key"]) or "(empty)"})
    people = _tagged(session, a.trip_id, _people_of(session, a.id))
    if tagged is not None and _tagged(session, a.trip_id, tagged) != people:
        names = [n for (n,) in session.query(TravelerIdentity.display_name).filter(
            TravelerIdentity.id.in_(people)).order_by(TravelerIdentity.display_name)]
        rows.append({"label": "For", "value": ", ".join(names)})
    return rows


def _linked_step(request: Request, session: Session, trip_id: str, activity_id: str,
                 done: str = "", **change) -> HTMLResponse:
    """Lock, move, cancel and the other buttons, on the host. Answers with the timeline as
    it is now either way; `done` is what it says when the host agreed."""
    from app import linked_edits
    user, failed = scope.user_of(request), ""
    trip = session.get(Trip, trip_id)
    a = session.get(TripActivity, activity_id)
    if a is None or a.trip_id != trip_id:
        raise HTTPException(404, "activity not found")
    try:
        linked_edits.send(session, user, trip_id, linked_edits.Change(**change), activity_id)
    except linked_edits.NotSaved as why:
        failed = str(why)
        if change.get("reason"):
            failed += f" Your reason was: “{change['reason']}”"
        elif change.get("proposed"):
            failed += f" You chose {fmt_datetime(change['proposed'][0])}."
        if why.why == linked_edits.GONE:
            return HTMLResponse("", headers={"HX-Redirect": "/trips"})
    session.expire_all()
    trip = session.get(Trip, trip_id)
    if trip is None:
        return HTMLResponse("", headers={"HX-Redirect": "/trips"})
    return _timeline_fragment(request, session, trip, message=failed or done, failed=failed)


def _modal_fields(t: activity_types.ActivityType, values: dict) -> list[dict]:
    """The type's own fields, without the Map link: that one field sits under
    the type picker (D-209), so the form never shows two."""
    rows = []
    for f in t.fields:
        if f["key"] == "mapLink":
            continue
        row = {"key": f["key"], "label": f["label"], "type": f["type"],
               "is_textarea": f["type"] == "textarea", "hint": f.get("hint", ""),
               "note": "", "value": values.get(f["key"], "")}
        if f["type"] == "datetime-local":
            _date_only_field(t.key, row)
        rows.append(row)
    return rows


# A booking can give a stay's dates and no times (YONDER-341). A datetime-local
# input shows a date-only value as blank, so the modal offered empty fields for
# dates the timeline showed. A stay gets the usual hotel times filled in, said
# so under the field; any other type shows a plain date field. Nothing is
# stored until the person saves.
_USUAL_TIME = {("lodging", "when"): "15:00", ("lodging", "endWhen"): "11:00"}


def _date_only_field(type_key: str, row: dict) -> None:
    v = str(row["value"] or "")
    if len(v) != 10 or v[4] != "-" or v[7] != "-":
        return
    usual = _USUAL_TIME.get((type_key, row["key"]))
    if usual:
        row["value"] = f"{v}T{usual}"
        row["note"] = "The booking gave no time, so this is the usual one. Change it if needed."
    else:
        row["type"] = "date"
        row["note"] = "The booking gave a date but no time."


@router.get("/{trip_id}/activity/new", response_class=HTMLResponse)
def new_activity(trip_id: str, request: Request, type: str = "",
                 session: Session = Depends(get_session)):
    if scope.trip_or_none(session, request, trip_id) is None:
        return HTMLResponse("", status_code=404)
    if _through_host(request, session, trip_id):
        return _linked_form(request, session, trip_id, activity_id=None, kind=type, values={})
    return templates.TemplateResponse(request, "_activity_modal.html",
        _activity_modal_ctx(request, trip_id, mode="create",
                            action=f"/trips/{trip_id}/activity",
                            atype=type, values={}, session=session))


@router.get("/{trip_id}/activity/from-link", response_class=HTMLResponse)
def activity_from_link(trip_id: str, request: Request,
                       session: Session = Depends(get_session)):
    """The Map link field, as soon as a link is pasted (D-209, YONDER-315/318).
    The whole form comes along, so nothing the person entered is lost:

    - no type chosen yet: the link suggests one, a place by its category
      (D-168) and directions as a road trip, and fills that type's fields;
    - a type chosen: it stays, and the link fills only fields that are still
      empty. The same fill runs again on save (app/trips/enrich.py).

    Nothing is saved here."""
    from app.trips.enrich import enrich_activity_values, fill_from_place
    from extract import place_url
    if scope.trip_or_none(session, request, trip_id) is None:
        return HTMLResponse("", status_code=404)
    q = request.query_params
    link = (q.get("mapLink") or "").strip()
    chosen = _type_or_none(q.get("activity_kind"))
    mine = ({f["key"]: v for f in chosen.fields if (v := (q.get(f["key"]) or "").strip())}
            if chosen else {})
    tagged = ([int(t) for t in q.getlist("traveler_ids") if t.isdigit()]
              if q.get("travelers_shown") else None)

    def form(atype, values, **extra):
        ctx = _activity_modal_ctx(request, trip_id, mode="create",
                                  action=f"/trips/{trip_id}/activity", atype=atype,
                                  values=values, session=session, tagged=tagged)
        ctx.update(discovery_item_id=q.get("discovery_item_id") or None,
                   edit_id=q.get("edit_id") or None, **extra)
        return templates.TemplateResponse(request, "_activity_modal.html", ctx)

    atype = chosen.key if chosen else None
    if not link:                                  # nothing pasted: the form as it was
        return form(atype, mine)
    full = place_url.resolved_url(link)           # a Google short link, expanded once
    try:
        if place_url.parse_place_url(full) is not None:
            link_type, link_values = places_svc.activity_from_link(full)
            link_values["mapLink"] = link         # keep what they pasted
        elif place_url.classify(full, expand=False) == "directions":
            link_type, link_values = "drive", {"mapLink": link}
        else:
            places_svc.activity_from_link(full)   # raises the explanation
            raise ValueError("That isn't a Google or Apple Maps link.")
    except ValueError as exc:
        return form(atype, {**mine, "mapLink": link}, link_error=str(exc))
    if chosen is None:                            # D-168: the link suggests the type
        atype = link_type
        values = enrich_activity_values(atype, link_values) if atype == "drive" else link_values
        return form(atype, values, from_link=True)
    values = fill_from_place(atype, mine, link_values)
    if atype == "drive" and link_type == "drive":
        values = enrich_activity_values(atype, values)   # From, To, Route, Distance
    return form(atype, values, from_link=True, kept_mine=True)


# Changing an activity's type reshapes the same record; it doesn't start a new
# one (D-248, owner 2026-11-18). A value moves to the new type under its own key,
# or under the key that means the same thing there. An event's Venue becomes a
# tour's Location, and a carrier stays the carrier. Values the new type has no
# field for travel along hidden, so switching back restores them.
_CARRY_FROM: dict[str, tuple[str, ...]] = {
    "address": ("location",),
    "location": ("address", "venue"),
    "provider": ("operator", "company"),
    "operator": ("provider", "company"),
    "company": ("provider", "operator"),
    "from": ("pickupLocation", "departurePort"),
    "to": ("dropoffLocation", "arrivalPort"),
    "pickupLocation": ("from", "departurePort"),
    "dropoffLocation": ("to", "arrivalPort"),
    "departurePort": ("from", "pickupLocation"),
    "arrivalPort": ("to", "dropoffLocation"),
}


def _carried_values(t: activity_types.ActivityType, posted) -> tuple[dict, dict]:
    """(values for type `t`'s fields, the rest to keep hidden) from the form as
    it stood under the previous type. Only activity field names are read, so
    the picker, Map link and travellers never leak in."""
    every = {f["key"] for typ in activity_types.all_types() for f in typ.fields}
    every.discard("mapLink")                     # it sits outside the field block
    had = {k: v for k in every if (v := (posted.get(k) or "").strip())}
    mine = {f["key"] for f in t.fields}
    values = {k: v for k, v in had.items() if k in mine}
    used = set(values)
    for key in mine - set(values):
        src = next((k for k in _CARRY_FROM.get(key, ()) if had.get(k) and k not in used), None)
        if src:
            values[key] = had[src]
            used.add(src)
    stash = {k: v for k, v in had.items() if k not in mine and k not in used}
    return values, stash


@router.get("/{trip_id}/activity/fields", response_class=HTMLResponse)
def activity_fields(trip_id: str, request: Request, activity_kind: str = ""):
    """Re-render just the dynamic field block when the type dropdown changes,
    keeping what was entered (D-248; until 5.0.2 it started empty and lost it).
    The Map link sits outside this block, so it stays (D-209). The selector is
    `activity_kind`, NOT `type`, because a detail field (lodging's sub-type) is
    itself named `type` and would otherwise shadow the selector in the posted
    form (Starlette .get() returns the LAST duplicate) — silently saving every
    manual lodging as a flight."""
    t = _type_or_none(activity_kind)
    values, stash = _carried_values(t, request.query_params) if t else ({}, {})
    return templates.TemplateResponse(request, "_activity_fields.html", {
        "request": request, "fields": _modal_fields(t, values) if t else [],
        "stash": stash})


@router.get("/{trip_id}/activity/{activity_id}/edit", response_class=HTMLResponse)
def edit_activity(trip_id: str, activity_id: str, request: Request,
                  session: Session = Depends(get_session)):
    a = session.get(TripActivity, activity_id)
    trip = scope.trip_or_none(session, request, trip_id) if a is not None else None
    # D-252: a viewer can't open a pure proposal by its id either.
    if (a is None or a.trip_id != trip_id or trip is None
            or not scope.visible_activities(session, scope.user_of(request), trip, [a])):
        return HTMLResponse("", status_code=404)
    if _through_host(request, session, trip_id):
        from app import linked_edits
        return _linked_form(request, session, trip_id, activity_id=a.id, kind=a.type,
                            values=a.values or {},
                            tagged=who.activity_map(session, [a.id]).get(a.id),
                            version=linked_edits.versions(session, trip).get(a.id, ""))
    return templates.TemplateResponse(request, "_activity_modal.html",
        _activity_modal_ctx(request, trip_id, mode="edit",
                            action=f"/trips/{trip_id}/activity/{a.id}",
                            atype=a.type, values=a.values or {}, session=session,
                            tagged=_people_of(session, a.id))
        | {"version": _form_version(session, a)})


def _form_version(session: Session, a: TripActivity) -> str:
    """A digest of what the item form writes: the type, the fields and who it is for."""
    return hashlib.sha256(json.dumps([a.type, a.values or {}, _people_of(session, a.id)],
                                     sort_keys=True).encode()).hexdigest()[:32]


def _collect_values(t: activity_types.ActivityType, form) -> dict:
    """Pull only this type's declared fields out of the posted form."""
    out = {}
    for f in t.fields:
        raw = (form.get(f["key"]) or "").strip()
        if raw:
            out[f["key"]] = raw
    return out


@router.post("/{trip_id}/activity", response_class=HTMLResponse)
def create_activity(trip_id: str, request: Request, form: FormData = Depends(form_data),
                    session: Session = Depends(get_session)):
    if _through_host(request, session, trip_id):
        return _save_through_host(request, session, trip_id, form)
    trip = scope.trip_or_none(session, request, trip_id)
    if trip is None:
        return HTMLResponse("", status_code=404)
    t = _type_or_none(form.get("activity_kind"))
    if t is None:
        # D-209: no default type. Hand the form back, link and travellers kept.
        ctx = _activity_modal_ctx(
            request, trip_id, mode="create", action=f"/trips/{trip_id}/activity",
            atype=None, values={"mapLink": (form.get("mapLink") or "").strip()},
            session=session,
            tagged=([int(x) for x in form.getlist("traveler_ids") if x.isdigit()]
                    if "travelers_shown" in form else None))
        ctx.update(type_error="Choose a type for this activity.",
                   discovery_item_id=form.get("discovery_item_id") or None)
        return templates.TemplateResponse(request, "_activity_modal.html", ctx)
    values, geo = prepare_activity(t.key, _collect_values(t, form),
                                   session=session, trip_id=trip_id)
    a = TripActivity(trip_id=trip_id, type=t.key, values=values, geo=geo,
                     starts_at=values.get("when") or "")
    session.add(a)
    session.flush()
    if "travelers_shown" in form:
        who.set_travelers(session, a.id, trip_id, form.getlist("traveler_ids"))
    item = _item_or_none(session, request, trip_id, form.get("discovery_item_id") or "")
    if item is not None:
        item.activity_id = a.id          # the Discover row now shows "On timeline"
    session.commit()
    if item is not None:
        return _refresh()            # stay on the Discover section + city it came from
    return _redirect(f"/trips/{trip_id}")


@router.post("/{trip_id}/activity/{activity_id}", response_class=HTMLResponse)
def update_activity(trip_id: str, activity_id: str, request: Request,
                    form: FormData = Depends(form_data),
                    session: Session = Depends(get_session)):
    if _through_host(request, session, trip_id):
        return _save_through_host(request, session, trip_id, form, activity_id)
    a = session.get(TripActivity, activity_id)
    if (a is None or a.trip_id != trip_id
            or scope.trip_or_none(session, request, trip_id) is None):
        return HTMLResponse("", status_code=404)
    return _save_here(request, session, a, form)


def _save_here(request: Request, session: Session, a: TripActivity, form) -> HTMLResponse:
    """Save the item form. One that was open while someone else changed the item, here or on
    another server, comes back with both instead (D-296): their change isn't undone by
    somebody who never saw it. A form without a version is from before there was one."""
    trip_id, activity_id, version = a.trip_id, a.id, form.get("version") or ""
    t = activity_types.get_type(form.get("activity_kind") or a.type)
    typed = _collect_values(t, form)
    if version and version != _form_version(session, a):
        return _changed_meanwhile(request, session, a, t, typed, form)
    values, geo = prepare_activity(t.key, typed,
                                   old_geo=a.geo if a.type == t.key else None,
                                   session=session, trip_id=trip_id, activity_id=a.id)
    # Looked at again with the item held, as a change from another server holds it. An
    # UPDATE, because SQLite ignores FOR UPDATE; it changes nothing.
    if not session.execute(text("UPDATE trip_activities SET id = id WHERE id = :id"),
                           {"id": a.id}).rowcount:
        return HTMLResponse("", status_code=404)
    session.refresh(a)
    if version and version != _form_version(session, a):
        session.rollback()                       # let go of it, and read it again
        a = session.get(TripActivity, activity_id, populate_existing=True)
        if a is None:                            # deleted in between
            return HTMLResponse("", status_code=404)
        return _changed_meanwhile(request, session, a, t, typed, form)
    a.type = t.key
    a.values = values
    a.geo = geo
    a.starts_at = values.get("when") or ""
    # Only touch the tags when the form showed the picker (a multi-traveller
    # trip); a solo trip's form never posts them, so nothing is cleared.
    if "travelers_shown" in form:
        who.set_travelers(session, a.id, trip_id, form.getlist("traveler_ids"))
    session.commit()
    return _redirect(f"/trips/{trip_id}")


def _changed_meanwhile(request: Request, session: Session, a: TripActivity, t, typed: dict,
                       form) -> HTMLResponse:
    tagged = ([int(x) for x in form.getlist("traveler_ids") if x.isdecimal()]
              if "travelers_shown" in form else None)
    ctx = _activity_modal_ctx(request, a.trip_id, mode="edit",
                              action=f"/trips/{a.trip_id}/activity/{a.id}", atype=t.key,
                              values=typed, session=session, tagged=tagged)
    ctx.update(version=_form_version(session, a),
               now=_how_it_is_now(session, a, t, typed, tagged),
               save_error="Someone changed this item in the meantime, so your change wasn't "
                          "saved." + _SAVE_AGAIN)
    return templates.TemplateResponse(request, "_activity_modal.html", ctx)


@router.post("/{trip_id}/activity/{activity_id}/delete", response_class=HTMLResponse)
def delete_activity(trip_id: str, activity_id: str, request: Request,
                    session: Session = Depends(get_session)):
    a = session.get(TripActivity, activity_id)
    if (a is not None and a.trip_id == trip_id
            and scope.trip_or_none(session, request, trip_id) is not None):
        who.clear_activity(session, a.id)
        from discover import items as discovery_items
        discovery_items.unlink_activity(session, a.id)
        from app import expenses as expenses_svc
        expenses_svc.unlink_activity(session, a.id)   # SPEC-10: keep the expense, unlinked
        from app import places as places_svc
        places_svc.unlink_activity(session, a.id)     # D-212: the place is off that trip
        session.delete(a)
        session.commit()
    return _redirect(f"/trips/{trip_id}")


# ----------------------------------------------------------------- cancel (D-268)
# SPEC-8 §19.1. A person cancels an item by hand; it stays on the timeline,
# marked, and counts for nothing. The reason is the person's own words, sent
# by the button's prompt (htmx `HX-Prompt`) or a `reason` form field.

@router.post("/{trip_id}/activity/{activity_id}/cancel", response_class=HTMLResponse)
def cancel_activity(trip_id: str, activity_id: str, request: Request,
                    reason: str | None = Depends(_reason_of),
                    form: FormData = Depends(form_data),
                    session: Session = Depends(get_session)):
    if _through_host(request, session, trip_id):
        return _linked_step(request, session, trip_id, activity_id, "Cancelled.",
                            cancelled=True, reason=reason, version=form.get("version"))
    trip, a = _proposal_item(session, request, trip_id, activity_id)
    _step(lambda: proposals.cancel(a, by=_user_id(request), reason=reason))
    session.commit()
    return _timeline_fragment(request, session, trip, message="Cancelled.")


@router.post("/{trip_id}/activity/{activity_id}/restore", response_class=HTMLResponse)
def restore_activity(trip_id: str, activity_id: str, request: Request, version: str = Form(""),
                     session: Session = Depends(get_session)):
    if _through_host(request, session, trip_id):
        return _linked_step(request, session, trip_id, activity_id, "Restored.",
                            cancelled=False, version=version)
    trip, a = _proposal_item(session, request, trip_id, activity_id)
    proposals.restore(a)
    session.commit()
    return _timeline_fragment(request, session, trip, message="Restored.")


# ----------------------------------------------------------------- proposals (D-253)
# SPEC-8 §16.3/§16.4, the web twin of the /api/v1 proposal endpoints. Each
# step is `proposals.*`, so the web, the API and MCP move and lock alike. Every
# route needs edit access: trip_or_none answers a viewer's write with 403 (and
# a demo server's, where nobody may edit, D-198), a stranger's with 404. Each
# answers with the Timeline fragment, so a move doesn't reload the page.

def _proposal_item(session: Session, request: Request, trip_id: str, activity_id: str):
    trip = scope.trip_or_none(session, request, trip_id)
    a = session.get(TripActivity, activity_id) if trip is not None else None
    if a is None or a.trip_id != trip_id:
        raise HTTPException(404, "activity not found")
    return trip, a


def _user_id(request: Request):
    return getattr(scope.user_of(request), "id", None)


def _timeline_fragment(request: Request, session: Session, trip: Trip,
                       undo: list[dict] | None = None, message: str = "",
                       failed: str = "") -> HTMLResponse:
    """The Timeline tab's body, re-rendered after a step. `undo` is what a lock
    replaced (§16.3: no confirm, but ten seconds to take it back). `failed`: why
    another server didn't make the change, for the day view on top of it."""
    import json
    user = scope.user_of(request)
    ctx = {"request": request, "trip": {"id": trip.id},
           "read_only": not _edits_timeline(session, trip, user),
           **_timeline_context(session, trip, user),
           "undo": json.dumps(undo) if undo else "", "toast": message}
    resp = templates.TemplateResponse(request, "_timeline.html", ctx)
    # Costs and the map count only firm items: tell them the timeline changed.
    resp.headers["HX-Trigger"] = (json.dumps({"rundere:timeline": {"failed": failed}}) if failed
                                  else "rundere:timeline")
    return resp


def _edits_timeline(session: Session, trip: Trip, user) -> bool:
    """Offer to change timeline items: on this server's trips to their editors, on a
    linked one to a traveller whose host takes their changes (SPEC-14 §9)."""
    if scope.can_edit_trip(session, user, trip):
        return True
    from app import linked_edits
    return linked_edits.open_now(session, user, trip)


def _step(fn):
    """A proposals step the item's state forbids → 409 with its reason."""
    try:
        return fn()
    except proposals.NotAllowed as err:
        raise HTTPException(409, str(err)) from None
    except ValueError as err:
        raise HTTPException(400, str(err)) from None


def _lock_snapshot(a: TripActivity) -> dict:
    """Everything a lock overwrites, so Undo can put it back exactly."""
    v = a.values or {}
    return {"id": a.id, "when": v.get("when") or "", "endWhen": v.get("endWhen") or "",
            "starts_at": a.starts_at or "", "proposed_start": a.proposed_start,
            "proposed_end": a.proposed_end, "proposed_by": a.proposed_by,
            "proposed_at": a.proposed_at.isoformat() if a.proposed_at else None}


def _day_choices(session: Session, trip: Trip, user) -> list[dict]:
    """Move to…'s days: the trip's date range, plus any day an item already
    sits on outside it."""
    days = {d.isoformat() for d in _trip_days(trip)}
    for a in scope.visible_activities(session, user, trip):
        s = proposals.shown_start(a)[:10]
        if proposals.is_day(s):
            days.add(s)
    return [{"day": d, "label": fmt_date(d)} for d in sorted(days)]


@router.get("/{trip_id}/activity/{activity_id}/move", response_class=HTMLResponse)
def move_activity_form(trip_id: str, activity_id: str, request: Request,
                       session: Session = Depends(get_session)):
    """Move to… (§16.3): the non-drag way to move an item, YONDER-209's
    accessible fallback. Opens only for someone who could make the move."""
    trip = scope.trip_or_none(session, request, trip_id)
    a = session.get(TripActivity, activity_id) if trip is not None else None
    if a is None or a.trip_id != trip_id:
        return HTMLResponse("", status_code=404)
    user = scope.user_of(request)
    if not _edits_timeline(session, trip, user):
        return HTMLResponse("", status_code=403)
    if a.type == proposals.NOTE:
        return HTMLResponse("", status_code=409)
    t = activity_types.get_type(a.type)
    shown = proposals.shown_start(a)
    from app import linked_edits
    return templates.TemplateResponse(request, "_move_modal.html", {
        "trip_id": trip_id, "version": linked_edits.versions(session, trip).get(a.id), "act": {"id": a.id, "title": t.title(a.values or {})},
        "days": _day_choices(session, trip, user),
        "current_day": shown[:10], "current_time": shown[11:16],
        "is_firm": proposals.has_firm_date(a)})


@router.post("/{trip_id}/activity/{activity_id}/move", response_class=HTMLResponse)
def move_activity(trip_id: str, activity_id: str, request: Request,
                  day: str = Form(""), time: str = Form(""),
                  after_id: str = Form(""), before_id: str = Form(""),
                  same_day: str = Form(""), version: str = Form(""),
                  session: Session = Depends(get_session)):
    """Write a proposal (§16.3): an exact `time` on `day`, or a placement — an
    hour after `after_id`, an hour before `before_id`, else after the day's last
    item, or the person's day start on an empty day. `day=unscheduled` sends a
    proposal to Unscheduled; a firm item is unlocked first (the two-click
    shortcut, confirmed in the form). `same_day` is the day view's move (D-261):
    409 unless the new start is on the day the item is shown on now."""
    if _through_host(request, session, trip_id):
        trip, a = session.get(Trip, trip_id), session.get(TripActivity, activity_id)
        if a is None or a.trip_id != trip_id:
            raise HTTPException(404, "activity not found")
        start = _move_start(session, request, trip, a, day, time, after_id, before_id, same_day)
        step = ({"action": "withdraw", "unlock": True} if start is None
                else {"proposed": (start, None)})
        return _linked_step(request, session, trip_id, activity_id, version=version, **step)
    trip, a = _proposal_item(session, request, trip_id, activity_id)
    uid = _user_id(request)
    start = _move_start(session, request, trip, a, day, time, after_id, before_id, same_day)
    if start is None:
        _step(lambda: proposals.withdraw(a, unlock_first=True, by=uid))
    else:
        _step(lambda: proposals.propose(a, start, by=uid))
    session.commit()
    return _timeline_fragment(request, session, trip)


def _move_start(session: Session, request: Request, trip: Trip, a: TripActivity, day: str,
                time: str, after_id: str, before_id: str, same_day: str) -> str | None:
    """The proposed start a move means; None is Unscheduled. Changes nothing."""
    if same_day and day == "unscheduled":
        raise HTTPException(409, "the day view can't unschedule an item (D-261)")
    if day == "unscheduled":
        return None
    if time:
        start = f"{day}T{time}"
    else:
        def neighbour(aid):
            if not aid:
                return None
            n = session.get(TripActivity, aid)
            if n is None or n.trip_id != trip.id:      # never another trip's times
                raise HTTPException(400, "after_id/before_id: not an item on this trip")
            return n
        after, before = neighbour(after_id), neighbour(before_id)
        if after is None and before is None and proposals.is_day(day):
            # Move to… with no time: after whatever is already on that day.
            on_day = sorted((o for o in scope.visible_activities(session, scope.user_of(request), trip)
                             if o.id != a.id and proposals.shown_start(o)[:10] == day
                             and proposals.parse_local(proposals.shown_start(o))),
                            key=proposals.shown_start)
            after = on_day[-1] if on_day else None
        from app.models import User
        uid = _user_id(request)
        user = session.get(User, uid) if uid else None
        start = _step(lambda: proposals.place(day, after=after, before=before,
                                              day_start=getattr(user, "day_start_time", None)))
    if same_day:
        _step(lambda: proposals.keep_day(a, start))
    return start


@router.post("/{trip_id}/activity/{activity_id}/lock", response_class=HTMLResponse)
def lock_activity(trip_id: str, activity_id: str, request: Request, version: str = Form(""),
                  session: Session = Depends(get_session)):
    """Lock it in: the proposed times become the firm ones (§16.3)."""
    if _through_host(request, session, trip_id):
        return _linked_step(request, session, trip_id, activity_id, "Locked in.",
                            action="lock", version=version)
    trip, a = _proposal_item(session, request, trip_id, activity_id)
    before = _lock_snapshot(a)
    _step(lambda: proposals.lock(a))
    session.commit()
    return _timeline_fragment(request, session, trip, undo=[before], message="Locked in.")


@router.post("/{trip_id}/lock", response_class=HTMLResponse)
def lock_all_activities(trip_id: str, request: Request, session: Session = Depends(get_session)):
    """Lock all: every item with a proposed time. Unscheduled items have no time
    to lock and stay where they are; Notes are always firm."""
    trip = scope.trip_or_none(session, request, trip_id)
    if trip is None:
        raise HTTPException(404, "trip not found")
    acts = (session.query(TripActivity)
            .filter(TripActivity.trip_id == trip.id, TripActivity.proposed_start.isnot(None),
                    TripActivity.type != proposals.NOTE).order_by(TripActivity.id).all())
    undo = []
    for a in acts:
        undo.append(_lock_snapshot(a))
        proposals.lock(a)
    session.commit()
    n = len(undo)
    return _timeline_fragment(request, session, trip, undo=undo,
                              message=f"Locked in {n} item{'' if n == 1 else 's'}.")


@router.post("/{trip_id}/lock/undo", response_class=HTMLResponse)
def undo_lock(trip_id: str, request: Request, undo: str = Form(""),
              session: Session = Depends(get_session)):
    """Undo a lock (§16.3's ten seconds). Each item goes back to exactly what it
    was, but only if it's still as the lock left it — firm at the locked time,
    nothing proposed since — so a late Undo can't overwrite someone's newer
    change. Only items on this trip; the times are checked like any other."""
    import json

    from app.models import User
    trip = scope.trip_or_none(session, request, trip_id)
    if trip is None:
        raise HTTPException(404, "trip not found")
    try:
        rows = json.loads(undo or "[]")
    except ValueError:
        rows = None
    if not isinstance(rows, list) or len(rows) > 1000:
        raise HTTPException(400, "undo: not a lock to take back")
    restored = 0
    for r in rows:
        a = session.get(TripActivity, str((r or {}).get("id", ""))) if isinstance(r, dict) else None
        if a is None or a.trip_id != trip.id or a.type == proposals.NOTE:
            continue
        locked_at = r.get("proposed_start") or ""
        if proposals.has_proposal(a) or (a.starts_at or "") != locked_at:
            continue                                   # changed since: leave it
        ok = all(not v or proposals.is_day(v) or proposals.parse_local(v)
                 for v in (r.get("when"), r.get("endWhen"), r.get("starts_at"),
                           r.get("proposed_start"), r.get("proposed_end")))
        if not ok:
            continue
        v = dict(a.values or {})
        for key in ("when", "endWhen"):
            if r.get(key):
                v[key] = r[key]
            else:
                v.pop(key, None)
        a.values = v
        a.starts_at = r.get("starts_at") or ""
        a.proposed_start, a.proposed_end = r.get("proposed_start"), r.get("proposed_end") or None
        # Who proposed it comes from the page, so only someone the trip is open to.
        by = r.get("proposed_by")
        proposer = session.get(User, by) if isinstance(by, str) else None
        a.proposed_by = by if (proposer is not None
                               and scope.trip_role(session, proposer, trip)) else None
        try:
            a.proposed_at = datetime.fromisoformat(r["proposed_at"]) if r.get("proposed_at") else None
        except ValueError:
            a.proposed_at = None
        restored += 1
    session.commit()
    return _timeline_fragment(request, session, trip,
                              message="Undone." if restored else "Changed since, so left as it is.")


@router.post("/{trip_id}/activity/{activity_id}/unlock", response_class=HTMLResponse)
def unlock_activity(trip_id: str, activity_id: str, request: Request, version: str = Form(""),
                    session: Session = Depends(get_session)):
    """Firm to proposed at the same times: it stays on its day, dashed, and
    stops counting towards planning (§16.3 step 1)."""
    if _through_host(request, session, trip_id):
        return _linked_step(request, session, trip_id, activity_id, action="unlock",
                            version=version)
    trip, a = _proposal_item(session, request, trip_id, activity_id)
    _step(lambda: proposals.unlock(a, by=_user_id(request)))
    session.commit()
    return _timeline_fragment(request, session, trip)


@router.post("/{trip_id}/activity/{activity_id}/proposal/withdraw", response_class=HTMLResponse)
def withdraw_proposal(trip_id: str, activity_id: str, request: Request,
                      version: str = Form(""), session: Session = Depends(get_session)):
    """Discard a firm item's proposal (the booking stays), or move a pure
    proposal to Unscheduled. Never deletes the item: Dismiss is Delete."""
    if _through_host(request, session, trip_id):
        return _linked_step(request, session, trip_id, activity_id, "The proposed time is gone.",
                            action="withdraw", version=version)
    trip, a = _proposal_item(session, request, trip_id, activity_id)
    outcome = _step(lambda: proposals.withdraw(a, by=_user_id(request)))
    session.commit()
    return _timeline_fragment(request, session, trip,
                              message="Proposal discarded." if outcome == "discarded"
                              else "Moved to Unscheduled.")


# ----------------------------------------------------------------- the day view (D-261)
# SPEC-8 §16.7, YONDER-418. One day as an hour grid, opened from its header on
# the timeline. It only reads: a drag or the time field posts to …/move with
# same_day (the server refuses another day), and lock and discard use the
# routes above, so the grid moves and locks exactly as the timeline does. Those
# answer with the timeline; the grid redraws itself on rundere:timeline.

def _hour_label(h: int) -> str:
    return f"{h % 12 or 12} {'AM' if h < 12 else 'PM'}"


def _day_view_context(session: Session, trip: Trip, user, day: str) -> dict:
    from app.trips import dayview
    from app import linked_edits
    sees = scope.sees_proposals(session, user, trip)
    can_edit = _edits_timeline(session, trip, user)
    versions = linked_edits.versions(session, trip)
    # D-252: what this person may see, where they see it — a viewer gets firm
    # items at firm times and never a proposal, exactly as on the timeline.
    acts = scope.visible_activities(session, user, trip)
    names = _roster_names(session, trip.id)
    tags = who.activity_map(session, [a.id for a in acts]) if len(names) > 1 else {}
    people = who.author_names(session, acts) if sees else {}
    days = {day, *(d.isoformat() for d in _trip_days(trip))}
    items = []
    for a in acts:
        if sees and proposals.has_proposal(a):
            # A proposed start with no proposed end (a date-only booking given
            # a time) still runs to its firm end: it spans the same days.
            firm_end = (a.values or {}).get("endWhen") or ""
            start = a.proposed_start
            end = a.proposed_end or (firm_end if firm_end[:10] >= start[:10] else "")
        else:
            start, end = a.starts_at or "", (a.values or {}).get("endWhen") or ""
        row = _activity_display(a, tags.get(a.id), names)
        row["version"] = versions.get(a.id)
        if sees:
            row = _plan_display(row, a, people)
        if proposals.is_day(start[:10]):
            days.add(start[:10])
        items.append({"start": start, "end": end, "row": row,
                      "end_label": fmt_time_only(end)})
    grid = dayview.layout(day, items)
    # Moving needs edit access and the editors' view (a demo server has neither,
    # D-198), and only on an item's first day: a hotel's later nights stay put.
    movable = sees and can_edit
    for b in grid["blocks"] + grid["all_day"]:
        b["can_move"] = movable and b["first_day"] and b["row"].get("can_move", False)
        b["time"] = (b["row"].get("shown_start") or "")[11:16]
    order = sorted(days)
    i = order.index(day)
    tops = [b["top"] for b in grid["blocks"]]
    day_start = getattr(user, "day_start_time", None) or proposals.DEFAULT_DAY_START
    first = min(tops) if tops else int(day_start[:2]) * 60
    return {"trip": {"id": trip.id}, "day": day, "day_label": fmt_date(day),
            "prev_day": order[i - 1] if i > 0 else "",
            "next_day": order[i + 1] if i + 1 < len(order) else "",
            "blocks": grid["blocks"], "all_day": grid["all_day"],
            "hours": [{"h": h, "label": _hour_label(h)} for h in range(24)],
            "scroll_to": max(0, first - 60),
            "can_drag": movable, "read_only": not can_edit, "snap": dayview.SNAP}


@router.get("/{trip_id}/day/{day}", response_class=HTMLResponse)
def day_view(trip_id: str, day: str, request: Request, session: Session = Depends(get_session)):
    """The day view (D-261): anyone who can see the trip can open it; only the
    trip's editors get handles, the time field and proposals."""
    trip = scope.trip_or_none(session, request, trip_id)
    if trip is None or not proposals.is_day(day):
        return HTMLResponse("", status_code=404)
    return templates.TemplateResponse(request, "_day_view.html",
                                      _day_view_context(session, trip, scope.user_of(request), day))
