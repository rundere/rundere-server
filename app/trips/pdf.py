"""Timeline PDF export — a shareable, print-friendly itinerary for people who
aren't on Yonder yet. Rendered server-side (HTML template → WeasyPrint), so the
web trip page and the iOS app hand out the identical document.

The content is the trip page's own timeline (`timeline_day_groups`), so the PDF
never drifts from what the owner sees. Internal-only data is left out: source
document links (they point at this server) and the edit affordances.

What else goes in is the downloader's choice (`Sections`, SPEC-8 §13, D-233):
times, addresses, maps and booking details by default, and optionally their own
packing list and Discover research, topic by topic. Nothing is looked up to make it.
"""
from __future__ import annotations

import io
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date

from sqlalchemy.orm import Session

from app.models import Trip
from app.trips import proposals, routes as trip_routes

# Fields that only make sense inside Yonder.
_OMIT_KEYS = {"sourceLink", "mapLink"}

# What each section flag covers (D-233). Address fields are street-level
# places; a drive's or taxi's ends are addresses too, a flight's or train's
# are airports and stations, which are the itinerary.
_ADDRESS_KEYS = {"address", "location", "pickupLocation", "dropoffLocation"}
_STREET_ENDS = {"drive", "taxi"}
# The itinerary itself, always printed. Any other field (confirmation codes,
# seats, notes, a field added later) counts as a booking detail, so a new
# field is left out of a "no details" handout rather than leaked into it.
_ITINERARY_KEYS = {"airline", "flightNumber", "from", "to", "operator", "trainNumber",
                   "route", "company", "name", "type", "duration", "provider", "venue",
                   "vessel", "departurePort", "arrivalPort", "title", "text"}
# Discover topics the PDF can carry, as the boxes under "My Discover research"
# offers them (D-233): every topic but packing, which is its own section. The
# language box covers all three language topics.
_BRIEFING_GROUPS = (("weather", ("weather",)), ("currency", ("currency",)),
                    ("plugs", ("plugs",)), ("visa", ("visa",)), ("safety", ("safety",)),
                    ("events", ("events",)), ("food", ("food",)),
                    ("language", ("language", "language_regional", "language_local")),
                    ("research", ("research",)))
_BRIEFING_TOPICS = tuple(t for _, ts in _BRIEFING_GROUPS for t in ts)
# Point roles for found addresses on two-ended trips worth a found address:
# the station, airport or port, not a street (those are typed).
_FOUND_ENDS = {"flight", "train", "cruise"}


# What one PDF draws, all its maps together (SPEC-13 §7.7): far past any real trip.
MAX_DRIVE_MAPS = 100
MAX_DRAWN = 120_000                      # points of lines; a pin is many points' work
_PIN_COST = 20
_CAPTION = 80                            # characters; a drive's map is 560 px wide
NO_ROUTE_MAP = "Map left out: this PDF already has as many route maps as it can hold."


# Laying out a PDF is this server's heaviest work, so one at a time. The next few
# wait a little, in a worker thread each; more than that are told to come back.
WAIT_SECONDS, _MAX_WAITING = 8, 4
RETRY_SECONDS = 15
BUSY = "The server is busy making another PDF. Try again in a moment."
_making, _queue = threading.Lock(), threading.BoundedSemaphore(_MAX_WAITING + 1)

# Laying out takes memory for the whole document until it is written. A trip many
# times longer than most is laid out in parts, each from a new page. An item is 1,
# plus its rows and text.
PART_SIZE = 800
_ROWS, _CHARACTERS = 5, 2500             # as much work as one more item


class Busy(RuntimeError):
    """Another PDF is being made. The message is for the person."""


@contextmanager
def _one_at_a_time() -> Iterator[None]:
    if not _queue.acquire(blocking=False):
        raise Busy(BUSY)
    try:
        if not _making.acquire(timeout=WAIT_SECONDS):
            raise Busy(BUSY)
        try:
            yield
        finally:
            _making.release()
    finally:
        _queue.release()


class _Budget:
    """Shared by every map in one PDF."""

    def __init__(self):
        from app.trips import maps
        self.tiles = maps.TileTime()
        self._drives, self._drawn = MAX_DRIVE_MAPS, MAX_DRAWN

    def take(self, points: int, *, pins: int = 0, drive_map: bool = False) -> bool:
        cost = points + pins * _PIN_COST
        if cost > self._drawn or drive_map and not self._drives:
            return False
        self._drawn -= cost
        self._drives -= drive_map
        return True


@dataclass(frozen=True)
class Sections:
    """What goes in the PDF. The defaults are the PDF before D-233, so a link
    or an app build that passes no flags gets exactly what it got before."""
    times: bool = True
    addresses: bool = True
    maps: bool = True
    details: bool = True
    packing: bool = False
    discover: bool = False
    # Which Discover topics (`_BRIEFING_GROUPS` keys); None = all of them.
    topics: frozenset[str] | None = None


_TRUE = {"1", "true", "on", "yes"}


def sections_from_query(params) -> Sections:
    """Sections from the trip page's Export form or a link. The form sends
    `pick=1` with only the ticked boxes, so there an absent flag is off; a
    link without `pick` keeps each default. Discover topics come as repeated
    `topic=` values; a link that names none gets them all."""
    explicit = "pick" in params
    vals = {}
    for name, default in vars(Sections()).items():
        if not isinstance(default, bool):
            continue
        raw = params.get(name)
        vals[name] = (default if not explicit else False) if raw is None \
            else raw.strip().lower() in _TRUE
    picked = params.getlist("topic") if hasattr(params, "getlist") else []
    return Sections(**vals, topics=pick_topics(picked, explicit=explicit))


def pick_topics(picked, *, explicit: bool = True) -> frozenset[str] | None:
    """The known topic boxes among `picked`; None (all) when nothing was picked
    and the caller didn't say it was choosing."""
    if not picked and not explicit:
        return None
    known = {k for k, _ in _BRIEFING_GROUPS}
    return frozenset(t for t in picked if t in known)


def _kind(atype: str, key: str, kind: str | None) -> str:
    if kind == "datetime-local":
        return "time"
    if key in _ADDRESS_KEYS or (key in ("from", "to") and atype in _STREET_ENDS):
        return "address"
    return "itinerary" if key in _ITINERARY_KEYS else "detail"


def _wanted(atype: str, f: dict, sec: Sections) -> bool:
    k = _kind(atype, f.get("key") or "", f.get("kind"))
    return {"time": sec.times, "address": sec.addresses,
            "detail": sec.details}.get(k, True)


def _field_rows(fields: list[dict], shown: set[str] = frozenset()) -> list[dict]:
    """Labelled rows for one activity, minus internal links and any value
    already printed as its title/subtitle (property name, address, …)."""
    rows = []
    for f in fields:
        if f.get("key") in _OMIT_KEYS or f.get("is_link") or f["value"] in shown:
            continue
        value = f["value"]
        if f.get("kind") == "datetime-local":
            value = trip_routes.fmt_datetime(value) or value
        rows.append({"label": f["label"], "value": value,
                     "long": f.get("kind") == "textarea"})
    return rows


def _start_row(a: dict) -> list[dict]:
    """Pair the start with the end ("Check-in"/"Check-out") when both exist;
    a lone start is already the time column."""
    if a.get("has_end") and a.get("start_display"):
        return [{"label": a["start_label"], "value": a["start_display"], "long": False}]
    return []


def _day_heading(day: str, fallback: str) -> str:
    """'2026-04-10' -> 'Friday, Apr 10, 2026'."""
    try:
        d = date.fromisoformat(day)
    except ValueError:
        return fallback
    return f"{d.strftime('%A')}, {trip_routes.fmt_date(day)}"


def _data_uri(img) -> str | None:
    if img is None:
        return None
    import base64
    return f"data:{img.mime};base64,{base64.b64encode(img.data).decode('ascii')}"


def _points(a: dict) -> dict[str, list[dict]]:
    by_role: dict[str, list[dict]] = {}
    for p in ((a.get("geo") or {}).get("points") or []):
        by_role.setdefault(p["role"], []).append(p)
    return by_role


def _route_line(a: dict) -> tuple[list[tuple[float, float]], bool]:
    """A drive's road line (decoded), or a straight dashed stand-in through its
    stops when no router answered."""
    from resolve.routing import decode_polyline
    geo = a.get("geo") or {}
    enc = (geo.get("route") or {}).get("polyline")
    if enc:
        try:
            return decode_polyline(enc, 6), False
        except Exception:
            pass
    pts = [(p["lat"], p["lon"]) for p in geo.get("points") or []]
    return pts, True


def _airport_label(p: dict) -> str:
    code = (p.get("label") or "").strip().upper()
    return code if code.isalpha() and len(code) <= 4 else ""


def _add_maps(days: list[dict]) -> dict:
    """Number every located place in timeline order and draw the maps: a
    'Getting there' map for flights, a 'Trip map' for everything on the
    ground, and an A→B map on each road trip. Returns the overview context;
    each activity dict gains `map_no` and (road trips) `route_map`, or
    `route_note` once the PDF has all the maps it can hold."""
    from app.trips import maps
    budget = _Budget()
    ground_markers, ground_lines = [], []
    flight_markers, flight_lines, seen_airports = [], [], set()
    legend: dict[str, str] = {}
    n = 0
    for day in days:
        for a in day["activities"]:
            pts = _points(a)
            if not pts:
                continue
            colour = maps.KIND_COLOURS.get(a["type"], maps.DEFAULT_COLOUR)
            if a["type"] == "flight":
                if "from" in pts and "to" in pts:
                    f, t = pts["from"][0], pts["to"][0]
                    arc = maps.great_circle((f["lat"], f["lon"]), (t["lat"], t["lon"]))
                    if budget.take(len(arc)):
                        flight_lines.append(maps.Line(arc, colour))
                    for p in (f, t):
                        key = (round(p["lat"], 3), round(p["lon"], 3))
                        if key not in seen_airports:
                            seen_airports.add(key)
                            flight_markers.append(maps.Marker(
                                p["lat"], p["lon"], _airport_label(p), colour))
                continue
            n += 1
            a["map_no"] = n
            legend.setdefault(a["type_label"], colour)
            anchor = (pts.get("place") or pts.get("from") or next(iter(pts.values())))[0]
            if a["type"] in ("drive", "taxi", "carRental", "train", "cruise") and len(
                    (a.get("geo") or {}).get("points") or []) >= 2:
                line, dashed = (_route_line(a) if a["type"] == "drive" else
                                ([(p["lat"], p["lon"]) for p in a["geo"]["points"]], True))
                if budget.take(len(line)):
                    ground_lines.append(maps.Line(line, colour, dashed=dashed))
                end = (pts.get("to") or [None])[0]
                if end:
                    ground_markers.append(maps.Marker(end["lat"], end["lon"], "", colour))
                if a["type"] == "drive":
                    if budget.take(len(line), pins=len(a["geo"]["points"]), drive_map=True):
                        a["route_map"] = _data_uri(_drive_map(a, colour, line, dashed,
                                                                budget.tiles))
                    else:
                        a["route_note"] = NO_ROUTE_MAP
            ground_markers.append(maps.Marker(anchor["lat"], anchor["lon"], str(n), colour))
    # Sized to share page 1 with the header and the first day of the timeline.
    trip_map = (maps.render_map(ground_markers, ground_lines, width=680, height=330,
                                tiles=budget.tiles)
                if ground_markers else None)
    flight_map = (maps.render_map(flight_markers, flight_lines, width=680, height=420,
                                  tiles=budget.tiles)
                  if flight_lines else None)
    return {
        "trip_map": _data_uri(trip_map), "flight_map": _data_uri(flight_map),
        "map_attribution": next((m.attribution for m in (trip_map, flight_map)
                                 if m is not None and m.attribution), ""),
        "legend": [{"label": k, "colour": v} for k, v in legend.items()],
    }


def _drive_map(a: dict, colour: str, line: list[tuple[float, float]], dashed: bool, tiles):
    """A road trip's own map: its route from A to B (stops lettered in order)."""
    from app.trips import maps
    pts = (a.get("geo") or {}).get("points") or []
    markers = [maps.Marker(p["lat"], p["lon"], chr(ord("A") + i) if i < 26 else "", colour,
                           caption=(p.get("label") or "")[:_CAPTION])
               for i, p in enumerate(pts)]
    return maps.render_map(markers, [maps.Line(line, colour, dashed=dashed)],
                           width=560, height=190, tiles=tiles)


def _found_rows(a: dict) -> list[dict]:
    """Addresses Run·dere already holds for an item's map pins (D-233): the
    street address Photon gave when it was located, or an airport's name and
    city from the bundled table. Only where nothing typed says the same."""
    typed = {f["key"] for f in a["fields"] if f.get("key") in _ADDRESS_KEYS}
    rows = []
    for p in (a.get("geo") or {}).get("points") or []:
        addr = (p.get("address") or "").strip()
        if not addr:
            continue
        role = p.get("role")
        if role == "place" and not typed:
            label = "Address (from the map)"
        elif role in ("from", "to") and a["type"] in _FOUND_ENDS:
            label = ("From" if role == "from" else "To") + " address"
            if p.get("source") != "airport":
                label += " (from the map)"
        else:
            continue
        rows.append({"label": label, "value": addr, "long": False})
    return rows


def _activity(a: dict, sec: Sections) -> dict:
    """One timeline item as the PDF prints it, with what `sec` leaves out
    gone: fields, the subtitle built from them, the time and the map link."""
    t = trip_routes.activity_types.get_type(a["type"])
    fields = [f for f in a["fields"] if _wanted(a["type"], f, sec)]
    subtitle = a["subtitle"]
    if len(fields) != len(a["fields"]):
        subtitle = t.subtitle({f["key"]: f["value"] for f in fields})
    out = {**a, "fields": fields, "subtitle": subtitle}
    if not sec.times:
        out["time_label"] = ""
    if not sec.addresses:
        out["map_url"] = None
    out["rows"] = ((_start_row(out) if sec.times else [])
                   + _field_rows(fields, {out["title"], subtitle})
                   + (_found_rows(out) if sec.addresses else []))
    return out


def _packing(session: Session, trip: Trip, user) -> list[dict] | None:
    """The downloader's own packing list, by bag (D-123): packed and to-pack
    lines, without "Suggested" or "Not needed". None when they have none."""
    from app.models import PackingItem
    uid = user.id if user is not None else None
    items = (session.query(PackingItem)
             .filter(PackingItem.trip_id == trip.id, PackingItem.user_id == uid,
                     PackingItem.status.in_(("draft", "packed"))).all())
    if not items:
        return None
    labels = trip_routes._bag_label_lookup(session, user)
    bags: dict[str, list] = {}
    for i in sorted(items, key=lambda i: (i.category or "", (i.label or "").lower())):
        bags.setdefault(labels.get(i.bag or "", "") or "No bag yet", []).append(
            {"label": i.label, "quantity": i.quantity or 1, "packed": i.status == "packed"})
    return [{"bag": k, "items": v} for k, v in bags.items()]


def _place(key: str | None) -> str:
    """A finding's place key as words: "FR:Nice" -> "Nice, FR"."""
    country, _, city = (key or "").partition(":")
    return f"{city}, {country}" if city else country


def _findings(session: Session, trip_id: str, user, topics) -> list:
    from app.models import DiscoveryFinding
    uid = user.id if user is not None else None
    return (session.query(DiscoveryFinding)
            .filter(DiscoveryFinding.trip_id == trip_id, DiscoveryFinding.user_id == uid,
                    DiscoveryFinding.topic.in_(topics),
                    DiscoveryFinding.status != "rejected").all())


def briefing_topics(session: Session, trip_id: str, user) -> list[dict]:
    """The topic boxes the Export form offers: the downloader's own topics on
    this trip that have something to print, in Discover's order."""
    have = {f.topic for f in _findings(session, trip_id, user, _BRIEFING_TOPICS)
            if (f.body_md or "").strip()}
    return [{"key": k, "label": trip_routes.TOPIC_LABELS.get(k, k)}
            for k, ts in _BRIEFING_GROUPS if have.intersection(ts)]


def _briefing(session: Session, trip: Trip, user,
              topics: frozenset[str] | None = None) -> list[dict] | None:
    """The downloader's own Discover research (4.1, per person): one section
    per topic they kept ticked, rejected findings left out."""
    wanted = [t for k, ts in _BRIEFING_GROUPS if topics is None or k in topics for t in ts]
    found = _findings(session, trip.id, user, wanted)
    from app.trips.trip_preferences import ASK_EVERYONE_LINE
    out = []
    for topic in wanted:
        fs = sorted((f for f in found if f.topic == topic and (f.body_md or "").strip()),
                    key=lambda f: f.place_key or "")
        if fs:
            out.append({"label": trip_routes.TOPIC_LABELS.get(topic, topic),
                        # D-289: as on the page, naming nobody.
                        "note": ASK_EVERYONE_LINE if topic == "food" else None,
                        "findings": [{"place": _place(f.place_key), "multi": len(fs) > 1,
                                      "body": trip_routes._render_md(f.body_md)}
                                     for f in fs]})
    return out or None


def timeline_context(session: Session, trip: Trip, sections: Sections | None = None,
                     user=None) -> dict:
    sec = sections or Sections()
    # D-252 (owner, 2026-11-26): the PDF prints firm, locked-in items only.
    groups = trip_routes.timeline_day_groups(
        session, trip, proposals.counting(trip_routes.trip_activities(session, trip.id)))
    days = []
    for g in groups:
        days.append({
            "heading": _day_heading(g["day"], g["label"]) if g["day"] else g["label"],
            "activities": [_activity(a, sec) for a in g["activities"]],
        })
    travellers = trip_routes._travelers_context(session, trip.id)["travelers"]
    today = date.today().isoformat()
    # Packing and Discover are personal: a viewer (D-199) gets neither.
    from app import scope
    personal = scope.can_edit_trip(session, user, trip)
    out = {
        "packing": _packing(session, trip, user) if sec.packing and personal else None,
        "briefing": _briefing(session, trip, user, sec.topics) if sec.discover and personal else None,
        "trip": {
            "name": trip.name,
            "dates": " – ".join(x for x in (trip_routes.fmt_date(trip.start_date),
                                            trip_routes.fmt_date(trip.end_date)) if x),
            "notes": (trip.notes or "").strip(),
        },
        "travellers": [t["name"] for t in travellers],
        "days": days,
        "generated": trip_routes.fmt_date(today),
    }
    # That was the last of the database. Maps and layout take seconds, so the
    # connection goes back first.
    session.commit()
    map_ctx = {"trip_map": None, "flight_map": None, "map_attribution": "", "legend": []}
    if sec.maps:
        try:
            map_ctx = _add_maps(days)
        except Exception:                # a map problem never costs the PDF
            import logging
            logging.getLogger("yonder.trips.pdf").warning("trip maps failed", exc_info=True)
    return {**map_ctx, **out}


def _legend_colour(a: dict) -> str:
    from app.trips.maps import DEFAULT_COLOUR, KIND_COLOURS
    return KIND_COLOURS.get(a.get("type"), DEFAULT_COLOUR)


def _html(ctx: dict, *, first: bool = True, last: bool = True, page: int = 1) -> str:
    tpl = trip_routes.templates.env.get_template("timeline_pdf.html")
    return tpl.render(legend_colour=_legend_colour, first=first, last=last, page=page, **ctx)


def render_timeline_html(session: Session, trip: Trip, sections: Sections | None = None,
                         user=None) -> str:
    return _html(timeline_context(session, trip, sections, user))


def _size(a: dict) -> float:
    text = sum(len(r["value"]) for r in a["rows"]) + len(a["title"] or "") + len(a["subtitle"] or "")
    return 1 + len(a["rows"]) / _ROWS + text / _CHARACTERS


def _parts(days: list[dict]) -> list[list[dict]]:
    """The days in parts of PART_SIZE or so; nearly every trip is one. A day that
    runs into the next part has its heading there again."""
    parts, size = [[]], 0.0
    for day in days:
        parts[-1].append({**day, "activities": []})
        for a in day["activities"]:
            if size + _size(a) > PART_SIZE and size:
                if not parts[-1][-1]["activities"]:
                    parts[-1].pop()
                    parts.append([{**day, "activities": []}])
                else:
                    parts.append([{**day, "heading": f"{day['heading']} (continued)",
                                   "activities": []}])
                size = 0.0
            size += _size(a)
            parts[-1][-1]["activities"].append(a)
    return parts


def render_timeline_pdf(session: Session, trip: Trip, sections: Sections | None = None,
                        user=None) -> bytes:
    """Raises Busy when other PDFs are being made."""
    from weasyprint import HTML          # heavy import; only on export

    session.commit()                     # nobody waits with a database connection
    with _one_at_a_time():
        ctx = timeline_context(session, trip, sections, user)
        parts = _parts(ctx.pop("days"))
        if len(parts) == 1:
            return HTML(string=_html({**ctx, "days": parts[0]})).write_pdf()
        from pypdf import PdfReader, PdfWriter
        whole = PdfWriter()
        for n, days in enumerate(parts):
            page = HTML(string=_html({**ctx, "days": days}, first=n == 0, last=n == len(parts) - 1,
                                     page=len(whole.pages) + 1)).write_pdf()
            whole.append(PdfReader(io.BytesIO(page)))
        whole.add_metadata({"/Title": f"{trip.name} — Timeline"})
        out = io.BytesIO()
        whole.write(out)
        return out.getvalue()


def pdf_filename(trip: Trip) -> str:
    """'Lisbon, Spring 2026' -> 'Lisbon-Spring-2026-timeline.pdf'."""
    slug = re.sub(r"[^A-Za-z0-9]+", "-", trip.name or "trip").strip("-") or "trip"
    return f"{slug}-timeline.pdf"


def pdf_response(session: Session, trip: Trip, download: bool = False,
                 sections: Sections | None = None, user=None):
    """The PDF as an HTTP response. Inline by default so a browser previews it
    (and can save/share from there); `download=True` forces a save."""
    from fastapi.responses import Response

    from app import scope
    if scope.seen_as_manager(session, user, trip):       # to look at, not to take (SPEC-16 §4.1)
        from fastapi import HTTPException
        raise HTTPException(status_code=403, detail="a managed account's trips can't be exported")
    disposition = "attachment" if download else "inline"
    return Response(
        render_timeline_pdf(session, trip, sections, user), media_type="application/pdf",
        headers={"Content-Disposition":
                 f'{disposition}; filename="{pdf_filename(trip)}"',
                 "Cache-Control": "no-store"})
