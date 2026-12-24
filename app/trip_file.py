"""Run·dere — the trip file (SPEC-13 §7.6, D-276): one trip its owner can hand
to someone else, who imports it as a trip of their own. It is a copy, and isn't
kept up to date.

    manifest.json        `scope: "trip"`, the server, who made it, the checksum
    trips/<trip id>.json the timeline, names and dates

**Writing** (`build`). The file goes to a person and a server the owner can't
call it back from, so it holds what a view-only guest would see (D-199, D-252)
and less:

- Never costs, documents, Discover, packing, comments, journals, the theme, or
  anyone's username, email, account or traveller id.
- **No proposals** (D-252): an item with no firm time is left out, and so is a
  proposed time on a firm one.
- **A pin leaves only with the field it came from** (`_Pins`): one taken from a
  link the owner kept back would give the link's place away.
- **Notes and booking references only if the owner ticks them.** Both also sit
  inside an activity's `values`, so `FIELDS` sorts every field of every type
  and the writer emits only what is listed there. A field nobody has sorted is
  not written, and tests/test_trip_file.py fails until someone does.

**Reading** (`read`, `import_trip`). app/archive_read.py does the hostile-file
checks; this module checks the references and writes the trip in one
transaction. The importer owns the copy. Nothing in the file can name an
account, a role or an owner, and nothing is looked up, sent or fetched.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import archive, archive_read, scope, server_identity
from app.archive import _dump, _People, _s, _z
from app.archive_read import DAMAGED, MB, BadArchive, Limits
from app.config import settings
from app.models import (AccountEvent, Origin, TravelerIdentity, Trip, TripActivity,
                        TripActivityTraveler, TripTraveler, User)
from app.trips import geo as geo_svc
from app.trips import proposals, who
from app.trips.types import TRIP_ACTIVITY_TYPES, _maps_link

SCOPE = "trip"
SOURCE = "import"                        # trips.source of an imported trip
VIA = "import"                           # origins.via
_PATH = re.compile(r"trips/[A-Za-z0-9_-]{1,64}\.json")

# One trip is small. These hold whatever TX_IMPORT_MAX_MB allows an account.
LIMITS = Limits(max_unpacked=17 * MB, max_manifest=1 * MB, max_json=16 * MB,
                max_values=300_000, max_depth=12)
# Far past what anyone enters for one trip, so a trip someone made always fits: a
# year of ten items a day is over it, three months of twenty isn't. What is costly to
# show has its own limits where it is shown (app/trips/pdf.py). A directions link has
# at most a couple dozen stops.
MAX_ITEMS, MAX_PEOPLE, MAX_STOPS = 2000, 200, 50      # as in trip-file.schema.json
MAX_PINS = 8000                          # in one trip
MAX_FIELDS = 15_000                        # filled in, in one trip
MAX_TEXT = 1_000_000                       # characters, all of a trip's text together
_LINE = 80                               # and a line break takes as much room as this
_PICTURE = re.compile("[\u2600-\u27bf\U0001f000-\U0001faff]")       # an emoji is drawn, not written
# Every page with a map, and the PDF, decodes and draws the road lines. A line
# from a router has a few hundred points.
MAX_LINE, MAX_LINES = 2000, 50_000       # points in one line, and in all of them
# Dates a trip can have here. Pages count days, and break near the last year
# there is (9999).
FIRST_YEAR, LAST_YEAR = 1900, 2199
MAX_DAYS = 5 * 366
TEXT_MAX, LABEL_MAX = 20_000, 1000
BAD_DATES = (f"This file has a date before {FIRST_YEAR} or after {LAST_YEAR}, or a trip longer "
             f"than {MAX_DAYS // 366} years.")


# --------------------------------------------------------------------------- what a type may carry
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

_TIMES = {"when", "endWhen"}
_WHEN = re.compile(r"\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}(:\d{2})?(Z|[+-]\d{2}:\d{2})?)?")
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
_OTHER_LINK = re.compile(r"\s*(?!https?:)([a-z][a-z0-9+.-]*://|(javascript|vbscript):|"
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


def _year_ok(text: str | None) -> bool:
    """No date, or one in a year a trip can be in."""
    return not text or FIRST_YEAR <= int(text[:4]) <= LAST_YEAR


def _too_long(start: str | None, end: str | None) -> bool:
    return bool(start and end
                and (date.fromisoformat(end) - date.fromisoformat(start)).days >= MAX_DAYS)


def _too_much(doc: dict) -> bool:
    """More pins, fields or text than a trip file may hold. Text counts as often as it is
    shown: a traveller's name again on each item it is for."""
    names = {p["ref"]: len(p["name"]) + 2 for p in doc["travellers"]}
    pins, fields, texts = 0, 0, [doc["notes"], doc["cancel_reason"]]
    room = sum(names.values())
    for item in doc["timeline"]:
        points = (item["geo"] or {}).get("points") or []
        pins += len(points)
        fields += len(item["values"])
        texts += [item["cancel_reason"], *item["values"].values()]
        texts += [t for p in points for t in (p["label"], p["address"])]
        room += sum(names[ref] for ref in item["for"])
    room += sum(len(t) + _LINE * (len(t.splitlines()) - 1
                                    + len(_PICTURE.findall(t))) for t in texts if t)
    return pins > MAX_PINS or fields > MAX_FIELDS or room > MAX_TEXT


def _day(value) -> str | None:
    """A real calendar date, or None."""
    try:
        return date.fromisoformat(value).isoformat() if len(value or "") == 10 else None
    except (TypeError, ValueError):
        return None


def _when(value) -> str | None:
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


def _road(polyline: str) -> list[tuple[float, float]] | None:
    """The points of a road line, or None when it isn't one."""
    from resolve.routing import decode_polyline
    if not _whole_numbers(polyline):
        return None
    try:
        points = decode_polyline(polyline)
    except IndexError:                   # a latitude with no longitude
        return None
    return points if all(-90 <= lat <= 90 and -180 <= lon <= 180 for lat, lon in points) else None


# --------------------------------------------------------------------------- writing
class NotPossible(ValueError):
    """The file can't be made. The message is for the person."""


def _values(a: TripActivity, *, notes: bool, booking: bool) -> dict:
    allowed, stored = FIELDS[a.type], dict(a.values or {})
    stored["when"] = a.starts_at or stored.get("when")
    keys = allowed.always + (allowed.booking if booking else ()) + (allowed.notes if notes else ())
    out = {}
    for key in keys:
        text = _s(stored.get(key))
        if key in _TIMES:
            text = _when(text)
        elif key == "mapLink" and text:
            # Anything but a map in the Map field may be a link to the booking.
            text = text.strip()
            text = text if _HTTP.match(text) and (booking or _map_page(text)) else None
        elif key == "sourceLink" and text and _OTHER_LINK.match(text):
            text = None                  # an importer would refuse the file
        if text:
            out[key] = text[:TEXT_MAX]
    return out


class _Pins:
    """Where a trip's items are, as far as the file may say. A pin, label or
    address leaves only if the field it came from does (SPEC-13 §7.6)."""

    def __init__(self, items: list[TripActivity], values: dict[str, dict]):
        self._values = values            # activity id -> what the file says of it
        self._road_left = MAX_LINES
        # Where the links that stay behind lead. Another item that names the same
        # place was given its pin (source "trip"), so that copy stays too.
        self._hidden = {(p["lat"], p["lon"]) for a in items for p in self._of(a)
                        if self._from_hidden_link(a, p)}

    @staticmethod
    def _of(a: TripActivity) -> list[dict]:
        return (a.geo or {}).get("points") or []

    def _link(self, a: TripActivity) -> tuple[str | None, bool]:
        """(the link the item was located from, whether it is in the file)."""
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
            if self._from_hidden_link(a, p) or (p.get("source") == "trip"
                                                and (p["lat"], p["lon"]) in self._hidden):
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
        road = _road(polyline) if polyline else None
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


def trip_document(session: Session, user: User, trip: Trip, *, notes: bool,
                  booking: bool) -> dict:
    """The trip as the file holds it. The caller has checked who is asking."""
    people = _People(session, user)
    for (tid,) in (session.query(TripTraveler.traveler_id)
                   .filter(TripTraveler.trip_id == trip.id)
                   .order_by(TripTraveler.traveler_id).all()):
        people.ref(tid)
    everything = scope.visible_activities(session, user, trip)
    items = [a for a in everything if a.type in FIELDS and not proposals.is_pure_proposal(a)
             and (notes or a.type != proposals.NOTE)]
    items.sort(key=lambda a: (a.starts_at or "", a.id))
    tagged = who.activity_map(session, [a.id for a in items])
    if len(items) > MAX_ITEMS:
        raise NotPossible(f"A trip file can hold {MAX_ITEMS} timeline items at most.")

    values = {a.id: _values(a, notes=notes, booking=booking) for a in items}
    start, end = _day(trip.start_date), _day(trip.end_date)
    if _too_long(start, end):
        raise NotPossible(f"A trip file can hold {MAX_DAYS // 366} years at most. "
                          "Check the trip's dates.")
    if not all(map(_year_ok, [start, end, *(v.get(k) for v in values.values() for k in _TIMES)])):
        raise NotPossible(f"A date on this trip is before {FIRST_YEAR} or after {LAST_YEAR}. "
                          "Correct it, then make the file.")
    pins = _Pins(everything, values)

    def cancelled(row) -> dict:
        reason = _s(row.cancel_reason) if notes else None      # free text, like a note
        return {"cancelled_at": _z(row.cancelled_at), "cancel_reason": reason and reason[:300]}

    doc = {
        "id": trip.id, "name": trip.name[:200],
        "start_date": start, "end_date": end,
        **cancelled(trip),
        "notes": (_s(trip.notes) or "")[:TEXT_MAX] or None if notes else None,
        "timeline": [{"id": a.id, "type": a.type, **cancelled(a),
                      "values": values[a.id], "geo": pins.geo(a),
                      "for": people.refs(tagged.get(a.id, []))}
                     for a in items],
    }
    doc["travellers"] = [{**p, "name": p["name"][:128]} for p in people.listing()]
    if len(doc["travellers"]) > MAX_PEOPLE:
        raise NotPossible(f"A trip file can hold {MAX_PEOPLE} people at most.")
    if _too_much(doc):
        raise NotPossible("This trip has more text or places than a trip file can hold.")
    return doc


def build(session: Session, user: User, trip: Trip, *, notes: bool = False,
          booking: bool = False) -> bytes:
    """The trip file. Raises NotPossible for a trip too large for one."""
    data = _dump(trip_document(session, user, trip, notes=notes, booking=booking))
    if (len(data) > LIMITS.max_json
            or archive_read.count_values(data) > LIMITS.max_values):
        raise NotPossible("This trip is too large for a trip file.")
    me = session.get(TravelerIdentity, user.traveler_id) if user.traveler_id else None
    path = f"trips/{trip.id}.json"
    manifest = {
        "format": archive.FORMAT, "format_version": archive.FORMAT_VERSION, "scope": SCOPE,
        "server_version": settings.app_version, "server_id": server_identity.server_id(),
        "exported_at": _z(datetime.now(timezone.utc)),
        # A traveller's name, as the trip's other people already see it. Never
        # the username, even when there is no name to give.
        "made_by": me.display_name[:128] if me is not None else None,
        "includes": {"notes": notes, "booking_references": booking},
        "files": [{"path": path, "section": "trip", "sha256": hashlib.sha256(data).hexdigest(),
                   "bytes": len(data), "count": None}],
    }
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(archive_read.MANIFEST, _dump(manifest))
        zf.writestr(path, data)
    return out.getvalue()


def file_name(trip: Trip, on: date | None = None, *, ascii_only: bool = True) -> str:
    """`rundere-trip-<name>-<YYYYMMDD>.zip`, made safe as archive_name() does."""
    name = "-".join(trip.name.split())
    safe = "".join(ch for ch in name if ch in "-_." or
                   (ch.isalnum() and (ch.isascii() if ascii_only else ch.isprintable())))
    day = (on or datetime.now(timezone.utc).date()).strftime("%Y%m%d")
    return f"rundere-trip-{safe[:60].strip('._-') or 'trip'}-{day}.zip"


# --------------------------------------------------------------------------- reading
@dataclass
class TripFile:
    """A trip file that passed every check, ready to show or import."""
    server_id: str
    made_by: str | None
    made_on: str
    trip: dict
    notes: bool
    booking: bool
    # What the import leaves out, by reason.
    unknown: int = 0                     # files or fields a newer server added
    unknown_types: int = 0               # items of a type this server doesn't have
    names: dict[str, str] = field(default_factory=dict)      # ref -> name


def read(path: Path) -> TripFile:
    """Check an uploaded trip file, or raise BadArchive. Reads no database."""
    with archive_read.Reader(path, known=lambda p: _PATH.fullmatch(p) is not None,
                             scope=SCOPE, manifest_schema="trip-manifest",
                             limits=LIMITS) as reader:
        if len(reader.files) != 1:
            raise BadArchive(DAMAGED)
        (name,) = reader.files
        doc = reader.json(name, "trip-file")
        manifest, unknown = reader.manifest, reader.unknown
    if name != f"trips/{doc['id']}.json":
        raise BadArchive(DAMAGED)
    out = TripFile(server_id=manifest["server_id"], made_by=_s((manifest["made_by"] or "").strip()),
                   made_on=manifest["exported_at"][:10], trip=doc,
                   notes=manifest["includes"]["notes"],
                   booking=manifest["includes"]["booking_references"], unknown=unknown)
    _check_trip(doc, out)
    return out


def _check_trip(doc: dict, out: TripFile) -> None:
    """What the schema can't say: dates that exist, references that lead
    somewhere, and only the fields a type has. Tidies `doc` in place."""
    doc["name"] = doc["name"].strip()
    if not doc["name"] or any(doc[k] and not _day(doc[k]) for k in ("start_date", "end_date")):
        raise BadArchive(DAMAGED)
    if (not _year_ok(doc["start_date"]) or not _year_ok(doc["end_date"])
            or _too_long(doc["start_date"], doc["end_date"])):
        raise BadArchive(BAD_DATES)
    for person in doc["travellers"]:
        person["name"] = " ".join(person["name"].split())
        if not person["name"] or person["ref"] in out.names:
            raise BadArchive(DAMAGED)
        out.names[person["ref"]] = person["name"]
    if sum(p["is_me"] for p in doc["travellers"]) > 1:
        raise BadArchive(DAMAGED)
    seen, items = set(), []
    for row in [doc, *doc["timeline"]]:
        if row["cancelled_at"] and _instant(row["cancelled_at"]) is None:
            raise BadArchive(DAMAGED)
        if not _year_ok(row["cancelled_at"]):
            raise BadArchive(BAD_DATES)
    road_points = 0
    for item in doc["timeline"]:
        if item["id"] in seen or not set(item["for"]) <= set(out.names):
            raise BadArchive(DAMAGED)
        seen.add(item["id"])
        if item["type"] not in TRIP_ACTIVITY_TYPES:
            out.unknown_types += 1
            continue
        fields = FIELDS[item["type"]]
        allowed = {*fields.always, *fields.booking, *fields.notes}
        for key in list(item["values"]):
            text = item["values"][key]
            if key not in allowed:
                del item["values"][key]
                out.unknown += 1
            elif (key in _TIMES and _when(text) != text
                  or key == "sourceLink" and _OTHER_LINK.match(text)):
                raise BadArchive(DAMAGED)
            elif key in _TIMES and not _year_ok(text):
                raise BadArchive(BAD_DATES)
        line = (item["geo"] or {}).get("route")
        if line and line["polyline"]:
            road = _road(line["polyline"])
            if road is None:
                raise BadArchive(DAMAGED)
            road_points += len(road)
            if len(road) > MAX_LINE or road_points > MAX_LINES:
                raise BadArchive(archive_read.TOO_BIG)
        items.append(item)
    doc["timeline"] = items
    if _too_much(doc):
        raise BadArchive(archive_read.TOO_BIG)


def _instant(text: str) -> datetime | None:
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


# --------------------------------------------------------------------------- importing
def _origins(session: Session, user: User, tf: TripFile, kind: str):
    return session.query(Origin).filter(
        Origin.user_id == user.id, Origin.via == VIA, Origin.server_id == tf.server_id,
        Origin.kind == kind)


def earlier(session: Session, user: User, tf: TripFile) -> tuple[Trip | None, bool]:
    """(the trip this file already is, for this person; whether they imported it
    before and it has gone since). Only a trip of their own counts: the answer
    must not say what anyone else here has."""
    def mine(trip_id: str) -> Trip | None:
        trip = session.get(Trip, trip_id)
        return trip if trip is not None and scope.trip_role(session, user, trip) == "owner" else None

    row = (_origins(session, user, tf, "trip").filter(Origin.origin_id == tf.trip["id"])
           .populate_existing().first())             # as it is now: import_trip asks twice
    if row is not None:
        trip = mine(row.local_id)
        return trip, trip is None
    # Their own trip, come back to the server it was made on.
    if tf.server_id == server_identity.server_id():
        return mine(tf.trip["id"]), False
    return None, False


def own_people(session: Session, user: User) -> dict[str, TravelerIdentity]:
    """The person's own people who could be reused for a name in a file, by
    name. Never someone with a login: being on a trip's roster lets them see and
    edit it (D-199), and a file must not open a trip to anyone."""
    rows = (session.query(TravelerIdentity).filter(TravelerIdentity.owner_id == user.id)
            .order_by(TravelerIdentity.id).all())
    logins = who.with_login(session, [r.id for r in rows])
    out: dict[str, TravelerIdentity] = {}
    for r in rows:
        if r.id not in logins and r.id != user.traveler_id and r.kind != "self":
            out.setdefault(r.display_name.casefold(), r)
    return out


def _free_name(name: str, taken: set[str]) -> str:
    """`name`, or "Mum (2)": names are unique among one person's people (D-265)."""
    out, n = name, 2
    while out in taken:
        tail = f" ({n})"
        out, n = name[:128 - len(tail)] + tail, n + 1
    return out


class Already(Exception):
    """This person has this trip; nothing was written."""


class NeedsAsking(Exception):
    """They deleted it after importing it, and haven't asked for it back."""


def import_trip(session: Session, user: User, tf: TripFile, *, me: str | None = None,
                reuse: set[str] | frozenset[str] = frozenset(), again: bool = False) -> Trip:
    """Write the trip, in one transaction, and commit. `me` is the ref of the
    name that is the importer, `reuse` the refs to match to their own people of
    the same name. Raises Already or NeedsAsking."""
    # One import at a time per person: the second waits here, then finds the first.
    session.get(User, user.id, with_for_update=True, populate_existing=True)
    _may_import(session, user, tf, again)
    try:
        trip = _write(session, user, tf, me=me, reuse=reuse, again=again)
        session.commit()
    except IntegrityError:
        session.rollback()
        if earlier(session, user, tf)[0] is None:
            raise
        raise Already from None          # a parallel request got there first
    except BaseException:
        session.rollback()
        raise
    return trip


def _may_import(session: Session, user: User, tf: TripFile, again: bool) -> None:
    trip, gone = earlier(session, user, tf)
    if trip is not None:
        raise Already
    if gone and not again:
        raise NeedsAsking


def _write(session: Session, user: User, tf: TripFile, *, me: str | None,
           reuse: set[str] | frozenset[str], again: bool) -> Trip:
    doc = tf.trip

    def cancelled(row: dict) -> dict:
        if not row["cancelled_at"]:
            return {}
        # Who cancelled isn't in the file, and isn't the importer.
        return {"cancelled_at": _instant(row["cancelled_at"]),
                "cancel_reason": proposals.clean_reason(row["cancel_reason"])}

    trip = Trip(name=doc["name"], start_date=doc["start_date"], end_date=doc["end_date"],
                notes=_s(doc["notes"]), source=SOURCE, owner_id=user.id, **cancelled(doc))
    session.add(trip)
    session.flush()
    # SQLite has no row lock to wait on, but from here on only we can write. An
    # import that finished between the first look and that flush shows now.
    _may_import(session, user, tf, again)

    people = _write_people(session, user, tf, me=me, reuse=reuse)
    for ident in people.values():
        who.add_to_roster(session, trip.id, ident, by=user)       # D-289: their own hand (D-276)
    roster = [i.id for i in people.values()]

    rows = [("trip", doc["id"], trip.id)]
    for item in doc["timeline"]:
        values = item["values"]
        act = TripActivity(trip_id=trip.id, type=item["type"], values=values,
                           starts_at=values.get("when") or "",
                           geo=_stored_geo(item), **cancelled(item))
        session.add(act)
        session.flush()
        rows.append(("activity", item["id"], act.id))
        for tid in who.normalize([people[ref].id for ref in item["for"]], roster):
            session.add(TripActivityTraveler(activity_id=act.id, traveler_id=tid))

    _remember(session, user, tf, rows)
    session.add(AccountEvent(user_id=user.id, actor_id=user.id, action="trip_imported",
                             detail=f"{len(doc['timeline'])} items, {len(people)} people"))
    session.flush()
    return trip


def _stored_geo(item: dict) -> dict | None:
    """The file's points, stored as if located here from these values, so the
    pin stands and nothing is looked up again."""
    geo = item["geo"]
    if not geo or not geo["points"] or not geo_svc._POINTS.get(item["type"]):
        return None
    out = {"points": geo["points"], "complete": geo["complete"], "at": geo_svc._now(),
           "key": geo_svc.fingerprint(item["type"], item["values"])}
    if geo["route"]:
        out["route"] = geo["route"]
    return out


def _write_people(session: Session, user: User, tf: TripFile, *, me: str | None,
                  reuse: set[str] | frozenset[str]) -> dict[str, TravelerIdentity]:
    """ref -> traveller, for every name in the file. "Me" in the file is
    whoever made it, so it gets no special treatment."""
    mine = own_people(session, user)
    taken = {n for (n,) in session.query(TravelerIdentity.display_name)
             .filter(TravelerIdentity.owner_id == user.id).all()}
    out: dict[str, TravelerIdentity] = {}
    for ref, name in tf.names.items():
        ident = None
        if ref == me and user.traveler_id is not None:
            ident = session.get(TravelerIdentity, user.traveler_id)
        elif ref in reuse:
            ident = mine.pop(name.casefold(), None)     # once: two Mums stay two people
        if ident is None:
            # A name and no more (D-100), as the trip page's "+ Add new" makes.
            ident = TravelerIdentity(display_name=_free_name(name, taken), kind="guest",
                                     generic=True, owner_id=user.id)
            taken.add(ident.display_name)
            session.add(ident)
            session.flush()
        out[ref] = ident
    return out


def _remember(session: Session, user: User, tf: TripFile,
              rows: list[tuple[str, str, str]]) -> None:
    """The `origins` rows that make a second import add nothing. After "bring it
    back" they point at the new rows. An activity's row stays where it is while
    what it points at is still on a trip: another file can carry the same ids."""
    known = {(o.kind, o.origin_id): o for kind in ("trip", "activity")
             for o in _origins(session, user, tf, kind).all()}
    here = {i for (i,) in session.query(TripActivity.id).join(Trip, Trip.id == TripActivity.trip_id)
            .filter(Trip.owner_id == user.id)}
    for kind, origin_id, local_id in rows:
        row = known.get((kind, origin_id))
        if row is None:
            session.add(Origin(user_id=user.id, via=VIA, server_id=tf.server_id, kind=kind,
                               origin_id=origin_id, local_id=local_id))
        elif kind == "trip" or row.local_id not in here:
            row.local_id = local_id
