"""Run·dere — what a trip's timeline may say outside this server (SPEC-13 §7.6).

A trip file (D-276) and a linked trip (SPEC-14 §4) both send a timeline to a
server the owner can't call it back from, so one set of rules decides what goes:

- `FIELDS` sorts every field of every activity type into always, booking
  references and notes. A field nobody has sorted isn't sent, and a test fails
  until someone does.
- `Pins`: a pin, label or address leaves only with the field it came from. One
  taken from a link the owner kept back would give the link's place away.

Both writers (app/trip_file.py, app/link_payload.py) use these and have none of their
own, so what one keeps back the other does too.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from urllib.parse import unquote, urlsplit

from app.archive import _s
from app.models import TripActivity
from app.trips import geo as geo_svc
from app.trips.types import _maps_link

# Every page with a map, and the PDF, decodes and draws the road lines. A line
# from a router has a few hundred points.
MAX_LINE, MAX_LINES = 2000, 50_000       # points in one line, and in all of them
# Dates a trip can have here. Pages count days, and break near the last year
# there is (9999).
FIRST_YEAR, LAST_YEAR = 1900, 2199
TEXT_MAX, LABEL_MAX = 20_000, 1000
MAX_STOPS = 50                           # on one item; a directions link has a couple dozen


@dataclass(frozen=True)
class Fields:
    """One activity type's fields, sorted by when they may leave the server."""
    always: tuple[str, ...]
    booking: tuple[str, ...] = ()        # codes, seats, and where the booking came from
    notes: tuple[str, ...] = ()


# `sourceLink` is a booking reference: an email's subject often holds the code,
# and a link to a booking often opens it.
_BOOKED = ("confirmation", "sourceLink")
_ENDS = ("when", "endWhen", "mapLink")

FIELDS: dict[str, Fields] = {
    "flight": Fields((*_ENDS, "airline", "flightNumber", "from", "to"), _BOOKED, ("notes",)),
    "train": Fields((*_ENDS, "operator", "trainNumber", "from", "to"), _BOOKED, ("notes",)),
    "drive": Fields((*_ENDS, "route", "from", "to", "distance"), ("sourceLink",), ("notes",)),
    "taxi": Fields((*_ENDS, "company", "from", "to"), _BOOKED, ("notes",)),
    "carRental": Fields((*_ENDS, "company", "pickupLocation", "dropoffLocation"),
                        _BOOKED, ("notes",)),
    "lodging": Fields((*_ENDS, "name", "type", "address"), _BOOKED, ("notes",)),
    "tour": Fields((*_ENDS, "duration", "name", "provider", "location"),
                   ("sourceLink",), ("notes",)),
    "event": Fields(("when", "mapLink", "name", "venue", "address"),
                    ("seat", "sourceLink"), ("notes",)),
    "dining": Fields(("when", "mapLink", "name", "address", "partySize"),
                     ("sourceLink",), ("notes",)),
    "cruise": Fields((*_ENDS, "operator", "vessel", "departurePort", "arrivalPort"),
                     ("cabin", "sourceLink"), ("notes",)),
    # A Note is a note, its title included: without notes the item isn't written.
    "note": Fields(("when",), ("sourceLink",), ("title", "text")),
}

TIMES = {"when", "endWhen"}
# Not \d, here or in schemas/link: that takes every script's digits, and a page that can't
# read a date is a page that doesn't open.
_WHEN = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
                   r"(T[0-9]{2}:[0-9]{2}(:[0-9]{2})?(Z|[+-][0-9]{2}:[0-9]{2})?)?")
_HTTP = re.compile(r"https?://", re.I)
# The countries Google has a site in. A name like google.<something> outside this
# list can be anyone's.
_GOOGLE = frozenset(f"{www}google.{tld}" for www in ("", "www.", "maps.") for tld in """
    com ac ad ae al am as at az ba be bf bg bi bj bs bt by ca cat cc cd cf cg ch ci cl cm cn
    co.ao co.bw co.ck co.cr co.id co.il co.in co.jp co.ke co.kr co.ls co.ma co.mz co.nz co.th co.tz
    co.ug co.uk co.uz co.ve co.vi co.za co.zm co.zw com.af com.ag com.ai com.ar com.au com.bd com.bh
    com.bn com.bo com.br com.bz com.co com.cu com.cy com.do com.ec com.eg com.et com.fj com.gh com.gi
    com.gt com.hk com.jm com.kh com.kw com.lb com.ly com.mm com.mt com.mx com.my com.na com.ng com.ni
    com.np com.om com.pa com.pe com.pg com.ph com.pk com.pr com.py com.qa com.sa com.sb com.sg com.sl
    com.sv com.tj com.tr com.tw com.ua com.uy com.vc com.vn cv cz de dj dk dm dz ee es fi fm fr ga ge
    gg gl gm gr gy hn hr ht hu ie im iq is it je jo kg ki kz la li lk lt lu lv md me mg mk ml mn mu mv
    mw ne nl no nr nu pl pn ps pt ro rs ru rw sc se sh si sk sm sn so sr st td tg tl tm tn to tt vu ws
    """.split())
# What follows /maps/ in a link to a place, a route, a search or a shared map.
_GOOGLE_PAGES = {"place", "dir", "search", "d"}
_APPLE_PAGES = {"place", "directions", "search", "p"}
# The Source field holds a link or plain text ("Re: your booking"). This is what a
# client could take for a link that isn't to a web page.
OTHER_LINK = re.compile(r"\s*(?!https?:)([a-z][a-z0-9+.-]*://|(javascript|vbscript):|"
                         r"data:[a-z]+/)", re.I)
_DIGITS = 6                              # most continuing characters in one polyline number


def _map_page(link: str) -> bool:
    """A link to Google or Apple Maps and to nothing else, by its exact host and
    path. Stricter than resolve/routing.py's is_maps_link, which decides what is
    worth asking a map about: here a wrong yes sends a booking link."""
    try:
        url = urlsplit(link)
        host, port = (url.hostname or "").lower(), url.port
    except ValueError:
        return False
    if url.scheme.lower() not in ("http", "https") or "@" in url.netloc or port:
        return False
    # "/maps/../url" is another page. Unwrapped until it stops changing, since a
    # server may read "%252e" as a dot too.
    path, plain = url.path, unquote(url.path)
    for _ in range(4):
        if plain == path:
            break
        path, plain = plain, unquote(plain)
    else:
        return False
    if {".", ".."} & set(re.split(r"[/\\]", plain)):
        return False
    parts = [p for p in url.path.split("/") if p]
    if host in _GOOGLE:
        if parts[:1] != ["maps"]:
            return host.startswith("maps.") and not parts
        return len(parts) == 1 or parts[1] in _GOOGLE_PAGES or parts[1].startswith("@")
    if host in ("goo.gl", "g.co"):
        return parts[:1] == ["maps"]
    if host in ("maps.apple.com", "maps.apple"):
        return not parts or parts[0] in _APPLE_PAGES
    return host == "maps.app.goo.gl"


def year_ok(text: str | None) -> bool:
    """No date, or one in a year a trip can be in."""
    return not text or FIRST_YEAR <= int(text[:4]) <= LAST_YEAR


def day(value) -> str | None:
    """A real calendar date, or None."""
    try:
        return date.fromisoformat(value).isoformat() if len(value or "") == 10 else None
    except (TypeError, ValueError):
        return None


def moment(value) -> str | None:
    """A date or a local time as the timeline stores it, or None."""
    text = str(value or "").strip().replace(" ", "T")
    if not _WHEN.fullmatch(text):
        return None
    try:
        datetime.fromisoformat(text)
    except ValueError:
        return None
    return text


def _whole_numbers(polyline: str) -> bool:
    """polyline6 (resolve/routing.py): a number is some characters that continue
    it (codes 95 to 126) and one that ends it (63 to 94). Checked before
    decoding, because decoding an endless number is quadratic."""
    run = 0
    for code in map(ord, polyline):
        if 95 <= code <= 126:
            run += 1
        elif 63 <= code <= 94:
            run = 0
        else:
            return False
        if run > _DIGITS:
            return False
    return run == 0


def decode_road(polyline: str) -> list[tuple[float, float]] | None:
    """The points of a road line, or None when it isn't one."""
    from resolve.routing import decode_polyline
    if not _whole_numbers(polyline):
        return None
    try:
        points = decode_polyline(polyline)
    except IndexError:                   # a latitude with no longitude
        return None
    return points if all(-90 <= lat <= 90 and -180 <= lon <= 180 for lat, lon in points) else None


def values_for(a: TripActivity, *, notes: bool, booking: bool) -> dict:
    allowed, stored = FIELDS[a.type], dict(a.values or {})
    stored["when"] = a.starts_at or stored.get("when")
    keys = allowed.always + (allowed.booking if booking else ()) + (allowed.notes if notes else ())
    out = {}
    for key in keys:
        text = _s(stored.get(key))
        if key in TIMES:
            text = moment(text)
        elif key == "mapLink" and text:
            # Anything but a map in the Map field may be a link to the booking.
            text = text.strip()
            text = text if _HTTP.match(text) and (booking or _map_page(text)) else None
        elif key == "sourceLink" and text and OTHER_LINK.match(text):
            text = None                  # an importer would refuse the file
        if text:
            out[key] = text[:TEXT_MAX]
    return out


class Pins:
    """Where a trip's items are, as far as another server may know. A pin, label or
    address leaves only if the field it came from does (SPEC-13 §7.6)."""

    def __init__(self, items: list[TripActivity], values: dict[str, dict]):
        self._values = values            # activity id -> what is sent of it
        self._road_left = MAX_LINES
        # Where the items that are sent lead by themselves. A pin with source "trip"
        # was copied from another item that names the same place, and nothing
        # recorded which: a withheld link may have led there. So it goes only if one
        # of these is at the same spot. Asking instead whether a withheld link leads
        # there would send the pin once that item is deleted or its link changes.
        # Booking references being sent changes nothing here (D-292): the first item
        # may be deleted, or only proposed, and then its place isn't sent either.
        self._sent = {(p["lat"], p["lon"]) for a in items
                      if a.id in values and len(self._of(a)) <= MAX_STOPS
                      for p in self._of(a)
                      if p.get("source") != "trip" and not self._from_hidden_link(a, p)}

    @staticmethod
    def _of(a: TripActivity) -> list[dict]:
        return (a.geo or {}).get("points") or []

    def _link(self, a: TripActivity) -> tuple[str | None, bool]:
        """(the link the item was located from, whether it is sent)."""
        link, sent = _maps_link(a.values or {}), self._values.get(a.id, {})
        return link, link in [(sent.get(k) or "").strip() for k in ("mapLink", "sourceLink")]

    def _from_hidden_link(self, a: TripActivity, p: dict) -> bool:
        link, sent = self._link(a)
        if sent:
            return False
        # A drive's stops all come from its link, whatever found each of them. A
        # capture's pins may come from the link that was captured.
        return p.get("source") in (None, "link") or bool(link) and (
            a.type == "drive" or p["source"] == "capture")

    def _label(self, a: TripActivity, p: dict) -> tuple[str, str | None]:
        """The point's label and address. A label that isn't in the item's own
        text (a capture's full place name, say) gives way to one that is."""
        label, address = str(p.get("label") or ""), _s(p.get("address"))
        sent = self._values[a.id]
        said = set(geo_svc._norm(" ".join(sent.values())).split())
        if not self._link(a)[1] and not set(geo_svc._norm(label).split()) <= said:
            tried = dict(geo_svc._POINTS[a.type]).get(p["role"])
            label = (geo_svc._query(a.type, p["role"], tried, sent) if tried else None) or ""
            address = None
        return label[:LABEL_MAX], address and address[:LABEL_MAX]

    def geo(self, a: TripActivity) -> dict | None:
        """`key` stays behind: it is a digest of values that may include a link
        the owner chose to leave out."""
        points = []
        for p in self._of(a):
            if self._from_hidden_link(a, p) or (
                    p.get("source") == "trip" and (p["lat"], p["lon"]) not in self._sent):
                continue
            label, address = self._label(a, p)
            points.append({"role": p["role"], "label": label, "lat": p["lat"], "lon": p["lon"],
                           "source": p.get("source") or "link", "address": address})
        if not points or len(points) > MAX_STOPS:
            return None
        whole = len(points) == len(self._of(a))      # a road through a missing pin shows it
        return {"points": points, "route": self._route(a.geo.get("route")) if whole else None,
                "complete": whole and bool(a.geo.get("complete"))}

    def _route(self, route: dict | None) -> dict | None:
        from resolve.routing import _simplify, encode_polyline
        if not route:
            return None
        minutes, polyline = route.get("duration_minutes"), _s(route.get("polyline"))
        road = decode_road(polyline) if polyline else None
        if road and len(road) > MAX_LINE:
            road = _simplify(road, MAX_LINE)
            polyline = encode_polyline(road)
        if not road or len(road) > self._road_left:
            polyline = None                          # the map joins the stops instead
        else:
            self._road_left -= len(road)
        return {"polyline": polyline, "distance_km": route.get("distance_km"),
                "duration_minutes": None if minutes is None else round(minutes),
                "provider": _s(route.get("provider"))}
