"""Match my next trip (SPEC-8 §15, D-259, YONDER-417).

`ui_theme = next-trip` draws the theme of the person's ongoing trip, else their
very next one. A trip's theme is, in order: its own (`trips.theme`, an editor's
override); the theme the local model proposed (`trips.theme_suggestion`); then
`themes.for_account` moves on to the person's `theme_fallback` and the server's
default.

The proposal (owner, 2026-11-29): the configured model is told the trip's
destinations and months of travel and the installed travel themes, and answers
with one of those ids. Rio may be Coast; Vail in February Winter, in July Forest.
The person can always override it on the trip.

- Place facts only: the cities of the airports flown into (bundled table,
  D-147), else the city and country of the located stays. Never people's names,
  the trip's name or notes, a street address, or anything about the travellers.
- Never while a page waits: a stale or missing proposal is made on a background
  thread and kept on the trip with a fingerprint of what it was made from.
- With AI off or the model unreachable there is simply no proposal (D-146).
"""
from __future__ import annotations

import calendar
import hashlib
import json
import logging
import threading
import time
from datetime import date

log = logging.getLogger("rundere.trip_themes")

_RETRY_S = 15 * 60                  # don't ask an unreachable model again for this long
_tried: dict[str, float] = {}       # trip id -> when a proposal was last attempted
_running: set[str] = set()
_lock = threading.Lock()

_CACHE_S = 60                       # how long a person's next-trip theme is reused
_cache: dict[tuple[str, str], tuple[float, str | None]] = {}


def forget(user_id: str | None = None) -> None:
    """Drop cached next-trip themes (one person's, or everyone's after a trip's
    theme changes), so the next page shows the change."""
    if user_id is None:
        _cache.clear()
    else:
        for k in [k for k in _cache if k[0] == user_id]:
            _cache.pop(k, None)


# --------------------------------------------------------------- which trip

def next_trip(session, user, now: str):
    """The ongoing trip, else the soonest upcoming one, among the person's own
    trips, those they travel on and the ones they joined on other servers (never a
    view-only share here or support access).
    "Ongoing" is the Trips list's rule (D-255); undated trips are skipped."""
    from app import scope
    from app.models import Trip
    from app.trips import nextup
    trips = [t for t in session.query(Trip).filter(scope.travel_filter(session, user)).all()
             if t.start_date]
    if not trips:
        return None
    status = nextup.trip_statuses(session, trips, now, user)
    ongoing = sorted((t for t in trips if status[t.id] == "inprogress"),
                     key=lambda t: t.start_date)
    upcoming = sorted((t for t in trips if status[t.id] == "upcoming"),
                      key=lambda t: t.start_date)
    return (ongoing or upcoming or [None])[0]


# --------------------------------------------------------------- what to ask

def _acts(session, trip) -> list:
    from app.models import TripActivity
    from app.trips import proposals
    # D-252: the theme follows the plan, not what's only proposed.
    return proposals.counting(session.query(TripActivity)
                              .filter(TripActivity.trip_id == trip.id)
                              .order_by(TripActivity.starts_at).all())


def inputs(session, trip) -> list[str]:
    """What the destinations are worked out from, read locally and cheaply: each
    located item's place fields and pins. Only for the fingerprint, so a page
    view can tell whether the proposal is stale without asking anyone."""
    from app.trips import geo
    out = []
    for a in _acts(session, trip):
        keys = sorted({k for _, tried in geo._POINTS.get(a.type, ()) for k in tried})
        if not keys:
            continue
        vals = {k: (a.values or {}).get(k) or "" for k in keys}
        pins = [(round(p.get("lat", 0), 2), round(p.get("lon", 0), 2))
                for p in ((a.geo or {}).get("points") or [])]
        out.append(json.dumps([a.type, vals, pins], sort_keys=True, ensure_ascii=False))
    return out


def destinations(session, trip) -> list[str]:
    """Where the trip goes, as "City, CC" place names only (background only: it
    may ask Photon). Discover's destination set (D-62: airports from the bundled
    table, the rest from the pins), leaving out the city the trip starts from;
    else the city and country in the stays' found addresses. Nothing about the
    people, never a street."""
    from resolve import airports
    acts = _acts(session, trip)
    out: list[str] = []

    def add(place: str | None) -> None:
        place = (place or "").strip()
        if place and place not in out:
            out.append(place)

    flights = [a for a in acts if a.type == "flight"]
    first = airports.lookup((flights[0].values or {}).get("from")) if flights else None
    home = ((first.municipality or "").lower(), (first.country or "").upper()) if first else None
    try:
        from app.trips.routes import _airport_resolver, _photon
        from discover.places import derive_locations
        for pl in derive_locations(acts, resolve_airport=_airport_resolver(),
                                   geocoder=_photon()).places:
            if pl.city and ((pl.city or "").lower(), (pl.country or "").upper()) != home:
                add(f"{pl.city}, {pl.country}" if pl.country else pl.city)
    except Exception:  # noqa: BLE001 - Photon down: what the table and pins give
        log.info("trip theme: destination lookup fell back", exc_info=True)
    if not out:
        for a in acts:
            if a.type == "flight":
                ap = airports.lookup((a.values or {}).get("to"))
                if ap and ap.municipality and (ap.municipality.lower(),
                                               (ap.country or "").upper()) != home:
                    add(f"{ap.municipality}, {ap.country}" if ap.country else ap.municipality)
            elif a.type == "lodging":
                for p in ((a.geo or {}).get("points") or []):
                    # A found address is "street, city, country": keep the last two.
                    parts = [x.strip() for x in (p.get("address") or "").split(",") if x.strip()]
                    if len(parts) >= 3:
                        add(", ".join(parts[-2:]))
    return out[:6]


def months(trip) -> list[str]:
    """The months the trip spans, "December 2026", at most three."""
    try:
        start = date.fromisoformat(trip.start_date[:10])
        end = date.fromisoformat((trip.end_date or trip.start_date)[:10])
    except (TypeError, ValueError):
        return []
    out, y, m = [], start.year, start.month
    while (y, m) <= (end.year, end.month) and len(out) < 3:
        out.append(f"{calendar.month_name[m]} {y}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _pool() -> list[dict]:
    """The themes the model may propose: every installed travel theme except
    those marked `match: false` (D-260), such as Work, which says what a trip is
    for rather than where it goes. Filtered here, before `fingerprint`, so
    installing such a theme doesn't make every trip ask again."""
    from app import themes
    return [t for t in themes.manifest("")["themes"]
            if t["id"] != themes.BASE and t.get("match", True)]


def fingerprint(source: list[str], when: list[str], pool: list[dict]) -> str:
    """What a proposal was made from: the trip's place inputs, its months and the
    installed themes. A change to any of them makes a new proposal."""
    raw = "|".join([";".join(source), ";".join(when), ";".join(t["id"] for t in pool)])
    return hashlib.sha256(raw.encode()).hexdigest()[:40]


def ask(llm, places: list[str], when: list[str], pool: list[dict]) -> str | None:
    """One schema-constrained call: the model must answer with an installed id."""
    from ai import client
    ids = [t["id"] for t in pool]
    listing = "\n".join(f"- {t['id']}: {t.get('name') or t['id']}. {t.get('description') or ''}"
                        f" Tags: {', '.join(t.get('tags') or [])}." for t in pool)
    prompt = ("Pick the travel theme that best evokes this destination at this time "
              "of year, from what you know about the place: its landscape, climate "
              "and season.\n"
              f"Destination: {'; '.join(places)}\n"
              f"When: {', '.join(when)}\n"
              f"Themes:\n{listing}\n"
              'Answer with JSON {"theme": "<one id from the list>"}.')
    schema = {"type": "object", "properties": {"theme": {"type": "string", "enum": ids}},
              "required": ["theme"]}
    reply = client.chat_json(llm, [{"role": "user", "content": prompt}], schema,
                             num_ctx=4096, name="trip_theme")
    try:
        got = json.loads(reply.content).get("theme")
    except (ValueError, AttributeError):
        return None
    return got if got in ids else None


def refresh(trip_id: str, user_id: str | None = None) -> str | None:
    """Make the trip's proposal if what it was made from changed. Runs off the
    request path; safe to repeat. Returns the proposal (or None)."""
    from app import ai, scope
    from app.db import SessionLocal
    from app.models import Trip
    with SessionLocal() as session:
        trip = session.get(Trip, trip_id)
        if trip is None or scope.is_linked(trip):
            return None
        when, pool = months(trip), _pool()
        key = fingerprint(inputs(session, trip), when, pool)
        if trip.theme_suggestion_key == key:
            return trip.theme_suggestion
        llm = ai.endpoint(ai.DISCOVER, user_id)
        places = destinations(session, trip) if llm is not None else []
        if not places or not pool or llm is None:
            # Nothing to ask, or nobody to ask: no proposal, and don't ask again
            # until something changes.
            trip.theme_suggestion, trip.theme_suggestion_key = None, key
            session.commit()
            return None
        try:
            got = ask(llm, places, when, pool)
        except Exception as ex:  # noqa: BLE001 - unreachable model: try later (D-146)
            log.info("trip theme: no proposal for a trip (%s)", type(ex).__name__)
            return None
        trip.theme_suggestion, trip.theme_suggestion_key = got, key
        session.commit()
    forget()
    return got


def _background(trip_id: str, user_id: str | None) -> None:
    try:
        refresh(trip_id, user_id)
    except Exception:  # noqa: BLE001 - a proposal never breaks anything
        log.warning("trip theme: proposal failed", exc_info=True)
    finally:
        with _lock:
            _running.discard(trip_id)


def ensure(session, trip, user_id: str | None = None) -> None:
    """Start a proposal in the background when the trip's is missing or stale.
    Cheap on the request path: local reads only, no model call. Never for a linked
    trip: another server's words go in no prompt and to no geocoder (SPEC-14 §7), so
    a person whose next trip is one gets their fallback theme."""
    from app import scope
    if scope.is_linked(trip):
        return
    try:
        key = fingerprint(inputs(session, trip), months(trip), _pool())
    except Exception:  # noqa: BLE001
        return
    if trip.theme_suggestion_key == key:
        return
    with _lock:
        if trip.id in _running or time.monotonic() - _tried.get(trip.id, -_RETRY_S) < _RETRY_S:
            return
        _running.add(trip.id)
        _tried[trip.id] = time.monotonic()
    threading.Thread(target=_background, args=(trip.id, user_id), daemon=True,
                     name="trip-theme").start()


# --------------------------------------------------------------- the theme

def for_next_trip(session, user, now: str) -> str | None:
    """The next trip's theme (its own, else the proposal), or None when there's
    no trip or neither is set. Reused for a minute per person."""
    from app import themes
    uid = str(getattr(user, "id", ""))
    hit = _cache.get((uid, now[:10]))
    if hit and time.monotonic() - hit[0] < _CACHE_S:
        return hit[1]
    trip = next_trip(session, user, now)
    got = None
    if trip is not None:
        if themes.is_known(trip.theme):              # an editor's choice wins
            got = trip.theme
        else:
            ensure(session, trip, uid or None)
            got = trip.theme_suggestion if themes.is_known(trip.theme_suggestion) else None
    _cache[(uid, now[:10])] = (time.monotonic(), got)
    return got
