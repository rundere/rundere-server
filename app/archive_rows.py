"""Run·dere — an account's archive as rows of this server (SPEC-13 §7, D-275).

What is in the file and what each part becomes, for app/archive_import.py, which
writes it. Nothing here asks the database anything.

    check(path)       every file read once, and a summary to preview
    trip_rows(doc)    one trip as rows, with new ids

app/archive_read.py has done the checks any hostile zip needs. This module holds
what the schemas leave open: dates that exist, references that lead somewhere,
values that fit their column, links that are links, and only the fields an activity
type has. A value that doesn't pass makes its trip or its row `Unfit`: that one is
left out and named, and the rest still comes over. Nothing is cut to fit.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import Float, Integer, String

from app import archive_shapes as shapes
from app import expenses as costs
from app import themes
from app.archive_read import DAMAGED, MB, TOO_BIG, BadArchive, Limits, Reader
from app.clock import valid_zone
from app.models import (DiscoveryExclusion, DiscoveryFinding, DiscoveryItem, DiscoveryProfile,
                        HomeProfile, PackingItem, PackingPlan, TravelerIdentity, Trip, TripActivity,
                        TripActivityTraveler, TripBudgetItem, TripBudgetTraveler, TripExpense,
                        TripExpenseComment, TripExpenseShare, TripRate, User)
from app.trip_file import (MAX_ITEMS, MAX_PEOPLE, _instant, _too_long,
                           _too_much)
from app.trip_outgoing import (FIELDS, MAX_LINE, MAX_LINES, MAX_STOPS, OTHER_LINK, TEXT_MAX, TIMES,
                               day, decode_road, moment, year_ok)
from app.trips import geo as geo_svc
from app.trips import proposals, who
from app.trips.types import TRIP_ACTIVITY_TYPES

log = logging.getLogger("rundere.import")

# A whole account: about ten times one with 300 trips and 10,000 items (SPEC-13
# §7.7 has the sizes and times measured, D-295). One JSON file is in memory at a time, so
# `max_json` and `max_values` bound that; MAX_JSON_TOTAL bounds the time.
MAX_JSON_TOTAL = 256 * MB
MAX_TRIPS, MAX_PERSONS, MAX_ALL_ITEMS = 3000, 2000, 100_000
# Everything on a trip besides its timeline: costs and their shares, comments,
# rates, Discover and packing. A trip is one transaction, so this bounds that too.
MAX_LINES_ON_TRIP, MAX_ALL_LINES = 10_000, 300_000


def limits(max_upload: int) -> Limits:
    """Documents barely compress, so what a file may unpack to follows the size
    an admin lets people upload (TX_IMPORT_MAX_MB)."""
    return Limits(max_unpacked=MAX_JSON_TOTAL + 2 * max_upload, max_json=32 * MB,
                  max_values=1_000_000, max_depth=24)


_TRIP = re.compile(r"trips/([A-Za-z0-9_-]{1,64})\.json")
_DOCUMENT = re.compile(r"documents/([0-9a-f]{64})\.(pdf|ics|eml|bin)")
UUID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_SERVER = re.compile(r"[A-Za-z0-9_-]{1,36}")
_ID = re.compile(r"[!-~]{1,64}")
# path -> schema. The last two are missing before 5.3.
_FILES = {"profile/account.json": "account", "profile/traveller.json": "traveller",
          "profile/discovery.json": "discovery", "profile/packing.json": "packing",
          "places.json": "places", "journal.json": "journal",
          "documents/index.json": "documents", "people.json": "people",
          "captures.json": "captures"}
_OPTIONAL = {"people.json", "captures.json"}
# trips.source as this server writes it. Anything else, a linked copy's (SPEC-14)
# included, becomes an ordinary trip of theirs.
_SOURCES = {"manual", "airtrail", "adventurelog", "resolver", "import"}


def _known(path: str) -> bool:
    return (path == "README.txt" or path in _FILES or _TRIP.fullmatch(path) is not None
            or _DOCUMENT.fullmatch(path) is not None)


# --------------------------------------------------------------------------- older archives (§7.4)
# schema -> the lists whose rows say where they came from before (§7.4). A trip
# and the traveller's own file say it themselves too.
_MOVED = {"traveller": (), "people": ("people",), "trip": ("timeline", "travellers"),
          "places": ("places", "lists"), "journal": ("entries",), "captures": ("captures",),
          "documents": ("documents",), "packing": ("inventory", "templates", "bags")}


class _Older:
    """What 5.3 added to format 1, filled in for an archive from before it, which
    is one with no `server_id`. Runs before the schema and sees anything at all, so
    it only ever adds a field that is missing. In such a file one name is one
    person, except that two in the same trip are two."""

    def __init__(self):
        self.old = False
        self._people: dict = {}

    def __call__(self, name: str, doc) -> None:
        if isinstance(doc, dict) and name in _MOVED:
            for row in [*([doc] if name in ("trip", "traveller") else []), *(
                    r for key in _MOVED[name] if isinstance(doc.get(key), list) for r in doc[key])]:
                if isinstance(row, dict):
                    row.setdefault("origins", [])
        if name == "manifest" and isinstance(doc, dict) and "server_id" not in doc:
            self.old = True
            doc["server_id"] = ""
        if name == "account" and isinstance(doc, dict) and isinstance(doc.get("household"), dict):
            doc["household"].setdefault("managed", False)     # and only read: nothing comes of it
        if not self.old or not isinstance(doc, dict):
            return
        if name == "account":
            doc.setdefault("household", None)
        if name == "trip":
            self._trip(doc)

    def _trip(self, doc: dict) -> None:
        def rows(key):
            value = doc.get(key)
            return [r for r in value if isinstance(r, dict)] if isinstance(value, list) else []
        doc.setdefault("my_preferences", None)
        doc.setdefault("hidden_costs", None)
        for row in [doc, *rows("timeline")]:
            for key in ("cancelled_at", "cancelled_by", "cancel_reason"):
                row.setdefault(key, None)
        for row in rows("planned_costs"):
            row.setdefault("due_on", None)
        seen: Counter = Counter()
        for row in rows("travellers"):
            name = str(row.get("name")).casefold()
            seen[name] += 1
            key = "me" if row.get("is_me") is True else (name, seen[name])
            row.setdefault("person", f"p{self._people.setdefault(key, len(self._people) + 1)}")
            row.setdefault("on_trip", None)


def open_archive(path: Path, max_upload: int) -> Reader:
    return Reader(path, known=_known, scope=None, manifest_schema="manifest",
                  limits=limits(max_upload), upgrade=_Older())


# --------------------------------------------------------------------------- fitting a value to its column
class Unfit(ValueError):
    """A value this server couldn't have written. The message is for the person
    and never quotes the file."""


def new_id() -> str:
    return str(uuid.uuid4())


@lru_cache(maxsize=None)
def _columns(model) -> tuple:
    names = {attr.columns[0]: attr.key for attr in model.__mapper__.column_attrs}
    return tuple((names[c], c.type, "null" if c.nullable else "default" if c.default is not None
                  or c.server_default is not None else "needed") for c in model.__table__.columns)


def make(model, **values):
    """A `model` row whose every value fits its column. SQLite would store what
    Postgres refuses half-way through a trip. Nothing is cut to fit: a value too
    long for the column was never written by Run·dere."""
    kinds = {name: (kind, null) for name, kind, null in _columns(model)}
    kept = {}
    for name, value in values.items():
        kind, null = kinds[name]
        if value is None:
            if null == "needed":
                raise Unfit("It isn't in the form Run·dere uses")
            if null == "null":
                kept[name] = None
            continue                     # the column's own default
        if isinstance(kind, String) and not isinstance(value, str):
            raise Unfit("It isn't in the form Run·dere uses")
        if isinstance(kind, String) and kind.length and len(value) > kind.length:
            raise Unfit("It has a text longer than Run·dere allows")
        if isinstance(kind, String) and len(value) > shapes.TEXT_MOST:
            raise Unfit("It has a text longer than Run·dere allows")
        if isinstance(kind, Integer):
            if not -2**31 < value < 2**31:
                raise Unfit("It has a number larger than Run·dere allows")
            value = int(value)               # to a schema 2.0 is an integer too
        if isinstance(kind, Float):
            value = _number(value)
        kept[name] = value
    return model(**kept)


def _number(value) -> float:
    try:
        value = float(value)
    except OverflowError:                # a whole number can be larger than any float
        value = math.inf
    if not math.isfinite(value):
        raise Unfit("It has a number larger than Run·dere allows")
    return value


def within(value, low: float, high: float):
    """A number the app itself would have taken, or None."""
    if value is not None and not low <= value <= high:
        raise Unfit("It has a number Run·dere can't use")
    return value


def when(text: str | None) -> datetime | None:
    if text is None:
        return None
    at = _instant(text)
    if at is None or not year_ok(text):
        raise Unfit("It has a date Run·dere can't use")
    return at


def a_day(text: str | None) -> str | None:
    if not text:
        return None
    if day(text) is None or not year_ok(text):
        raise Unfit("It has a date Run·dere can't use")
    return text


def one_of(value, allowed, other):
    return value if value in allowed else other


class Links:
    """Text from the file on its way to a page. A link that isn't http(s) is left
    out (§7.7) and counted."""

    def __init__(self):
        self.dropped = 0
        self.lost: Counter = Counter()

    def url(self, text: str | None) -> str | None:
        text = (text or "").strip()
        if not text:
            return None
        if re.match(r"https?://", text, re.I) and _parses(text):
            return text
        self.dropped += 1
        return None

    def loose(self, value, shape=shapes.ANY):
        """A value the schema leaves open (Discover's data, a packing plan's
        notes). Anything of another shape than the app stores is left out, and
        so is any text in it that a page could take for a script."""
        return self._safe(shapes.shaped(value, shape, self.lost))

    def _safe(self, value):
        if isinstance(value, str):
            if OTHER_LINK.match(value):
                self.dropped += 1
                return ""
            return value
        if isinstance(value, dict):
            return {k: self._safe(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._safe(v) for v in value]
        return value

    def sources(self, value) -> list | None:
        rows = self.loose(value, shapes.SOURCES)
        for row in rows or []:
            if "url" in row:
                row["url"] = self.url(row["url"])
        return rows


def _parses(url: str) -> bool:
    """Pages show a link's host, and `http://[` has none to take apart."""
    try:
        return bool(urlsplit(url).netloc)
    except ValueError:
        return False


def coordinates(lat, lon) -> tuple[float | None, float | None]:
    if lat is None or lon is None:
        return None, None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise Unfit("It has a place that isn't on the map")
    return lat, lon


def place_columns(place: dict | None) -> dict:
    if place is None:
        return {}
    lat, lon = coordinates(place["lat"], place["lon"])
    return {"place_lat": lat, "place_lon": lon, "place_label": place["label"],
            "place_accuracy_m": within(place["accuracy_m"], 0, 1e7)}


def _currency(text: str | None) -> str | None:
    if text is not None and text not in costs._iso_codes():
        raise Unfit("It has a currency Run·dere doesn't know")
    return text


def _amount(text: str) -> str:
    """As it is in the file: rounding it again could move a balance by a cent."""
    if len(text) > 32 or not text.isascii() or not 0 <= Decimal(text) <= costs._MAX_AMOUNT:
        raise Unfit("It has an amount Run·dere can't use")
    return text


def _rate(row: dict) -> dict:
    rate = row["rate"]
    if rate is not None and (not re.fullmatch(r"[0-9]{1,20}(\.[0-9]{1,10})?", rate)
                             or not Decimal(rate)):
        raise Unfit("It has an exchange rate Run·dere can't use")
    return {"rate": rate, "rate_source": row["rate_source"], "rate_date": a_day(row["rate_date"])}


# (kind, id in the archive) -> the row here, or None: what app/archive_import.py knows.
Find = Callable[[str, "str | None"], "str | None"]


# --------------------------------------------------------------------------- a trip
@dataclass
class TripRows:
    """One trip, ready to write. The ids are new, so nothing needs a look at the
    database before all of it is there."""
    trip: Trip
    rows: list = field(default_factory=list)
    activities: list[tuple[str, TripActivity]] = field(default_factory=list)
    no_proposal: list[TripActivity] = field(default_factory=list)
    here: Counter = field(default_factory=Counter)
    totals: dict[str, str] = field(default_factory=dict)
    left_out: Counter = field(default_factory=Counter)


def _geo(item: dict) -> dict | None:
    """Where an item is, from the archive's copy of the stored value. Kept as if
    located here, so nothing is looked up. Points or a road that aren't whole are
    left out, and the map joins the stops."""
    from resolve.routing import _simplify, encode_polyline
    geo = item["geo"]
    if not isinstance(geo, dict) or not geo_svc._POINTS.get(item["type"]):
        return None
    points = []
    for p in geo.get("points") if isinstance(geo.get("points"), list) else []:
        if (not isinstance(p, dict) or p.get("role") not in ("from", "to", "via", "place")
                or not all(type(p.get(k)) in (int, float) for k in ("lat", "lon"))
                or not (-90 <= p["lat"] <= 90 and -180 <= p["lon"] <= 180)):
            return None
        source = str(p.get("source") or "link")
        points.append({"role": p["role"], "label": str(p.get("label") or "")[:1000],
                       "lat": p["lat"], "lon": p["lon"],
                       "source": source if re.fullmatch(r"[a-z]{1,16}", source) else "link",
                       "address": str(p["address"])[:1000] if p.get("address") else None})
    if not points or len(points) > MAX_STOPS:
        return None
    out = {"points": points, "complete": geo.get("complete") is True, "at": geo_svc._now(),
           "key": geo_svc.fingerprint(item["type"], item["values"])}
    route = geo.get("route")
    if isinstance(route, dict):
        line = route.get("polyline")
        road = decode_road(line) if isinstance(line, str) and line else None
        if road and len(road) > MAX_LINE:                # as a trip file thins it
            line = encode_polyline(_simplify(road, MAX_LINE))

        def number(key: str, most: int):
            n = route.get(key)
            return n if type(n) in (int, float) and 0 <= n <= most else None
        provider = route.get("provider")
        out["route"] = {
            "polyline": line if road else None,
            "distance_km": number("distance_km", 100_000),
            "duration_minutes": number("duration_minutes", 1_000_000),
            "provider": provider if isinstance(provider, str)
            and re.fullmatch(r"[a-z]{1,16}", provider) else None}
    return out


def _tidy_timeline(doc: dict, links: Links, left_out: Counter) -> None:
    """Hold the timeline to the types and fields this server has, in place."""
    names = {p["ref"] for p in doc["travellers"]}
    seen, items, road = set(), [], 0
    for item in doc["timeline"]:
        if item["id"] in seen or not 0 < len(item["id"]) <= 64 or not set(item["for"]) <= names:
            raise Unfit("It isn't in the form Run·dere uses")
        seen.add(item["id"])
        if item["type"] not in TRIP_ACTIVITY_TYPES:
            left_out["types"] += 1
            continue
        fields = FIELDS[item["type"]]
        allowed = {*fields.always, *fields.booking, *fields.notes}
        values = {}
        for key, text in item["values"].items():
            if key not in allowed:
                left_out["fields"] += 1
                continue
            text = "" if text is None else str(text)
            if len(text) > TEXT_MAX:
                raise Unfit("It has a text longer than Run·dere allows")
            if key in TIMES and text:
                text = moment(text)
                if text is None or not year_ok(text):
                    raise Unfit("It has a date Run·dere can't use")
            elif key == "mapLink":
                text = links.url(text) or ""
            elif key == "sourceLink" and OTHER_LINK.match(text):
                links.dropped += 1
                text = ""
            values[key] = text
        item["values"], item["geo"] = values, _geo(item)
        line = ((item["geo"] or {}).get("route") or {}).get("polyline")
        if line:
            points = len(decode_road(line))
            # Past a trip's share of points the map joins the stops (§7.7).
            if road + points > MAX_LINES:
                item["geo"]["route"]["polyline"] = None
            else:
                road += points
        items.append(item)
    doc["timeline"] = items


def trip_rows(doc: dict, user: User, people: dict[str, int], me: str | None,
              find: Find) -> TripRows:
    """`doc`, an owned trip's file, as rows of `user`'s. `people` is ref -> their
    traveller here, `me` the ref that is the importer, `find` leads to their bags and
    inventory. Raises Unfit, and then
    nothing of the trip is written."""
    links = Links()
    left_out: Counter = Counter()
    refs = [p["ref"] for p in doc["travellers"]]
    if (len(set(refs)) != len(refs) or not set(refs) <= set(people)
            or not doc["name"].strip()):
        raise Unfit("It isn't in the form Run·dere uses")
    if (len(refs) > MAX_PEOPLE or len(doc["timeline"]) > MAX_ITEMS
            or _lines(doc) > MAX_LINES_ON_TRIP):
        raise Unfit("It has more on it than this server takes for one trip")
    start, end = a_day(doc["start_date"]), a_day(doc["end_date"])
    if _too_long(start, end):
        raise Unfit("It is longer than 5 years")
    _tidy_timeline(doc, links, left_out)
    if _too_much(doc):
        raise Unfit("It has more on it than this server takes for one trip")

    def cancelled(row: dict) -> dict:
        if not row["cancelled_at"]:
            return {}
        return {"cancelled_at": when(row["cancelled_at"]),
                "cancelled_by": user.id if row["cancelled_by"] == "me" else None,
                "cancel_reason": proposals.clean_reason(row["cancel_reason"])}

    def stamps(row: dict) -> dict:
        return {k: when(row[k]) for k in ("created_at", "updated_at")}

    theme = doc["theme"] if themes.is_known(doc["theme"]) else None
    left_out["themes"] += bool(doc["theme"]) and theme is None
    trip = make(Trip, id=new_id(), owner_id=user.id, name=doc["name"].strip(), start_date=start,
                end_date=end, notes=doc["notes"], source=one_of(doc["source"], _SOURCES, "manual"),
                expense_currency=_currency(doc["expense_currency"]), theme=theme,
                **cancelled(doc), **stamps(doc))
    out = TripRows(trip=trip, left_out=left_out)
    roster = {people[p["ref"]] for p in doc["travellers"] if p["on_trip"] is not False}

    # The timeline, with the ids its costs and Discover point at.
    acts: dict[str, str] = {}
    for item in doc["timeline"]:
        starts_at = moment(item["starts_at"]) if item["starts_at"] else ""
        if starts_at is None or not year_ok(starts_at):
            raise Unfit("It has a date Run·dere can't use")
        proposed = {}
        if (p := item["proposal"]) is not None:
            times = {k: moment(p[k]) for k in ("starts_at", "ends_at") if p[k]}
            if None in times.values() or not all(year_ok(t) for t in times.values()):
                raise Unfit("It has a date Run·dere can't use")
            proposed = {"proposed_start": times.get("starts_at"),
                        "proposed_end": times.get("ends_at"),
                        "proposed_by": user.id if p["by_me"] else None,
                        "proposed_at": when(p["proposed_at"])}
        act = make(TripActivity, id=new_id(), trip_id=trip.id, type=item["type"],
                   starts_at=starts_at, values=item["values"], geo=item["geo"], **proposed,
                   **cancelled(item), **stamps(item))
        if not proposed:
            out.no_proposal.append(act)
        acts[item["id"]] = act.id
        out.activities.append((item["id"], act))
        for tid in who.normalize([people[r] for r in item["for"]], roster):
            out.rows.append(TripActivityTraveler(activity_id=act.id, traveler_id=tid))
    out.here["items"] = len(out.activities)

    _cost_rows(doc, user, people, trip, acts, links, stamps, out)
    _discover_rows(doc["discover"], user, trip, acts, links, stamps, out)
    _packing_rows(doc["packing"], user, trip, find, links, stamps, out)
    if me is not None and (doc["my_preferences"] or {}).get("answer") == "no":
        out.here["said_no"] = 1
    left_out["links"] += links.dropped
    left_out["fields"] += links.lost["fields"]
    return out


def _cost_rows(doc, user, people, trip, acts, links, stamps, out: TripRows) -> None:
    planned: dict[str, str] = {}

    def person(ref: str) -> int:
        if ref not in people:
            raise Unfit("It isn't in the form Run·dere uses")
        return people[ref]

    def common(row: dict) -> dict:
        return {"id": new_id(), "trip_id": trip.id, "owner_id": user.id, "title": row["title"],
                "amount": _amount(row["amount"]), "currency": _currency(row["currency"]),
                "category": one_of(row["category"], costs.CATEGORIES, "other"),
                "activity_id": acts.get(row["activity_id"]), "notes": row["notes"],
                "source": row["source"], **_rate(row), **stamps(row)}
    for b in doc["planned_costs"]:
        row = make(TripBudgetItem, **common(b), status=one_of(b["status"], ("draft", "kept"), "kept"),
                   start_date=a_day(b["start_date"]), end_date=a_day(b["end_date"]),
                   due_on=a_day(b["due_on"]), place_key=b["place_key"],
                   sources=links.sources(b["sources"]))
        planned[b["id"]] = row.id
        out.rows.append(row)
        out.rows += [TripBudgetTraveler(budget_item_id=row.id, traveler_id=t)
                     for t in {person(r) for r in b["for"]}]
    expenses: dict[str, str] = {}
    totals: dict[str, Decimal] = {}
    for e in doc["expenses"]:
        row = make(TripExpense, **common(e), kind=e["kind"], spent_on=a_day(e["spent_on"]),
                   payer_id=person(e["payer"]), split=one_of(e["split"], ("equal", "exact"), "exact"),
                   budget_item_id=planned.get(e["budget_item_id"]), **place_columns(e["place"]))
        shares = {person(s["traveller"]): _amount(s["amount"]) for s in e["shares"]}
        if len(shares) != len(e["shares"]):
            raise Unfit("It isn't in the form Run·dere uses")
        # As app/expenses.py build_shares: or the balances wouldn't come out at 0.
        if sum(map(Decimal, shares.values())) != Decimal(row.amount):
            raise Unfit("It has a cost whose shares don't add up to it")
        expenses[e["id"]] = row.id
        out.rows.append(row)
        out.rows += [make(TripExpenseShare, expense_id=row.id, traveler_id=t, amount=a)
                     for t, a in shares.items()]
        if e["kind"] == costs.EXPENSE:
            totals[row.currency] = totals.get(row.currency, Decimal(0)) + Decimal(row.amount)
    for r in {(r["currency"], r["quote"], r["rate_date"]): r for r in doc["rates"]}.values():
        out.rows.append(make(TripRate, id=new_id(), trip_id=trip.id, currency=_currency(r["currency"]),
                             quote=_currency(r["quote"]), as_of=a_day(r["as_of"]), source=r["source"],
                             fetched_at=when(r["fetched_at"]), rate_date=a_day(r["rate_date"]),
                             rate=_rate({**r, "rate_source": None})["rate"]))
    comments = 0
    for c in doc["my_comments"]:
        if c["expense_id"] in expenses:
            comments += 1
            out.rows.append(make(TripExpenseComment, id=new_id(), trip_id=trip.id, author_id=user.id,
                                 expense_id=expenses[c["expense_id"]], body=c["body"],
                                 created_at=when(c["created_at"])))
    out.here.update(expenses=len(expenses), planned_costs=len(planned), comments=comments)
    out.totals = {c: str(t) for c, t in totals.items()}


def _discover_rows(doc, user, trip, acts, links, stamps, out: TripRows) -> None:
    for f in doc["findings"]:
        finding = make(DiscoveryFinding, id=new_id(), trip_id=trip.id, user_id=user.id,
                       topic=f["topic"], scope=f["scope"], place_key=f["place_key"],
                       status=one_of(f["status"], ("draft", "approved", "edited", "rejected"), "draft"),
                       body_md=f["body_md"], data=links.loose(f["data"], shapes.FINDING),
                       sources=links.sources(f["sources"]), confidence=f["confidence"],
                       resolver=f["resolver"], steer_note=f["steer_note"],
                       generated_at=when(f["generated_at"]))
        out.rows.append(finding)
        for i in f["items"]:
            lat, lon = coordinates(i["lat"], i["lon"])
            plain = {k: i[k] for k in (
                "topic", "place_key", "kind", "name", "neighbourhood", "address", "what_to_get",
                "starts_on", "ends_on", "when_text", "venue", "details", "duration",
                "booking", "agent", "hidden", "hidden_reason", "edited")}
            out.rows.append(make(
                DiscoveryItem, id=new_id(), finding_id=finding.id, trip_id=trip.id, user_id=user.id,
                lat=lat, lon=lon, website=links.url(i["website"]), sources=links.sources(i["sources"]),
                extra=links.loose(i["extra"], shapes.ITEM_EXTRA),
                # The page draws it as that many signs (discover/items.py takes no other).
                price_tier=within(i["price_tier"], 1, 4), origin=one_of(i["origin"], ("local", "agent"),
                                                                    "agent"),
                activity_id=acts.get(i["activity_id"]), **plain, **stamps(i)))
    out.rows += [make(DiscoveryExclusion, id=new_id(), trip_id=trip.id, user_id=user.id, place_key=k)
                 for k in dict.fromkeys(doc["excluded_places"])]
    out.here["findings"] = len(doc["findings"])


# What a packing line's bag may be besides one of the person's own (app/trips/routes.py).
_BAG_KINDS = ("backpack", "carry_on", "checked", "personal_item", "suitcase", "worn")


def _packing_rows(doc, user, trip, find: Find, links, stamps, out: TripRows) -> None:
    if doc is None:
        return
    plan_id = None
    if (p := doc["plan"]) is not None:
        notes = {k: links.loose(p[k], shape) for k, shape in shapes.PLAN.items()}
        bags = [find("bag", b) for b in notes["bag_ids"] or []]
        plan = make(PackingPlan, id=new_id(), trip_id=trip.id, user_id=user.id,
                    # One that was still running isn't running here.
                    status="failed" if p["status"] == "running" else p["status"],
                    # The templates it used, by their ids here (D-230).
                    archetypes=[{**a, "id": find("template", a.get("id")) or "",
                                 "label": a.get("label") or ""}
                                for a in notes["archetypes"] or []] or None,
                    manual_archetypes=[t for t in (
                        find("template", a) for a in notes["manual_archetypes"] or []) if t] or None,
                    bag_ids=[b for b in bags if b] or None, context=notes["context"],
                    warnings=notes["warnings"] or [], tasks=notes["tasks"] or [],
                    generated_at=when(p["generated_at"]), finished_at=when(p["finished_at"]))
        plan_id = plan.id
        out.rows.append(plan)
    for i in doc["items"]:
        bag = find("bag", i["bag"]) or one_of(i["bag"], _BAG_KINDS, None)
        plain = {k: i[k] for k in ("label", "category", "quantity", "reason", "source", "swap_for",
                                   "edited")}
        key, owned = i["item_key"], find("inventory", i["inventory_item_id"])
        if key == f"inv:{i['inventory_item_id']}" and owned:
            key = f"inv:{owned}"         # or a new plan would list it a second time
        out.rows.append(make(
            PackingItem, id=new_id(), plan_id=plan_id, trip_id=trip.id, user_id=user.id, bag=bag,
            status=one_of(i["status"], ("draft", "packed", "removed", "omitted", "suggested"),
                          "draft"),
            item_key=key, inventory_item_id=owned, **plain, **stamps(i)))
    out.here["packing"] = len(doc["items"])


# --------------------------------------------------------------------------- the check, once, on upload
def claims(row: dict) -> list[list[str]]:
    """Where a row says it was before: [server, id there]. Only ever a claim, and
    one that isn't an id is no claim."""
    out = [[o["server_id"], o["id"]] for o in row["origins"]
           if (not o["server_id"] or _SERVER.fullmatch(o["server_id"])) and _ID.fullmatch(o["id"])]
    return [c for n, c in enumerate(out) if c not in out[:n]]


def journal_text(entry: dict) -> str:
    """What an entry says, short. The same on both servers while nobody edits it."""
    said = [entry["entry_date"], entry["body"], Links().loose(entry["values"], shapes.JOURNAL_VALUES)]
    return hashlib.sha256(json.dumps(said, sort_keys=True).encode()).hexdigest()[:16]


def _lines(doc: dict) -> int:
    return (sum(len(r["origins"]) for r in (doc, *doc["timeline"], *doc["travellers"]))
            + sum(1 + len(e["shares"]) for e in doc["expenses"])
            + sum(1 + len(b["for"]) for b in doc["planned_costs"])
            + sum(1 + len(f["items"]) for f in doc["discover"]["findings"])
            + len(doc["discover"]["excluded_places"]) + len(doc["my_comments"]) + len(doc["rates"])
            + len(doc["packing"]["items"] if doc["packing"] else ()))


def _ids(rows: list[dict]) -> list[str]:
    ids = [r["id"] for r in rows]
    if len(set(ids)) != len(ids) or not all(0 < len(i) <= 64 for i in ids):
        raise BadArchive(DAMAGED)
    return ids


def check(path: Path, max_upload: int) -> dict:
    """Read every file once and return what the preview needs, as plain JSON. It
    is kept beside the upload, so the page doesn't read 300 trips each time it is
    opened. Raises BadArchive. Reads no database."""
    with open_archive(path, max_upload) as r:
        paths = set(r.files)
        if not {p for p in _FILES if p not in _OPTIONAL} <= paths:
            raise BadArchive(DAMAGED)
        if sum(f["bytes"] for p, f in r.files.items()
               if not _DOCUMENT.fullmatch(p)) > MAX_JSON_TOTAL:
            raise BadArchive(TOO_BIG)
        trips = sorted(p for p in paths if _TRIP.fullmatch(p))
        if len(trips) > MAX_TRIPS:
            raise BadArchive(TOO_BIG)
        manifest = r.manifest
        if manifest["server_id"] and not _SERVER.fullmatch(manifest["server_id"]):
            raise BadArchive(DAMAGED)

        def read(name: str) -> dict:
            return r.json(name, _FILES[name])
        plan: dict = {
            "server_id": manifest["server_id"], "username": manifest["username"][:64],
            "exported_at": manifest["exported_at"], "ids": {}, "count": {}, "trips": [],
            "shared": [], "people": [], "origins": {}, "documents": []}

        def moved(kind: str, rows: list[dict]) -> int:
            """Keep what they say of where they were before. Returns how much."""
            said = {r["id"]: c for r in rows if (c := claims(r))}
            plan["origins"].setdefault(kind, {}).update(said)
            return sum(map(len, said.values()))
        account = read("profile/account.json")
        plan["look"] = {k: account[k] for k in ("theme", "scenery", "theme_every", "theme_fallback")}
        me = read("profile/traveller.json")
        plan["me"], plan["homes"] = me["traveller"], len(me["homes"])
        plan["me_origins"] = claims(me)
        plan["discovery"] = bool((read("profile/discovery.json")["profile"] or {}).get("values"))
        packing, lines = read("profile/packing.json"), 0
        plan["packing"] = bool((packing["profile"] or {}).get("values"))
        for kind, key in (("inventory", "inventory"), ("template", "templates"), ("bag", "bags")):
            plan["ids"][kind] = _ids(packing[key])
            lines += moved(kind, packing[key])
        del packing
        people: dict[str, dict] = {}
        if "people.json" in paths:
            for p in read("people.json")["people"]:
                if p["person"] in people or not _name(p["name"]):
                    raise BadArchive(DAMAGED)
                people[p["person"]] = {"person": p["person"], "name": _name(p["name"]), "full": True,
                                       "in_household": p["in_household"], "trips": [],
                                       "origins": claims(p)}
        items = 0
        for name in trips:
            doc = r.json(name, "trip")
            items += len(doc["timeline"])
            lines += _lines(doc)
            if items > MAX_ALL_ITEMS or lines > MAX_ALL_LINES or len(people) > MAX_PERSONS:
                raise BadArchive(TOO_BIG)
            _check_trip(doc, name, plan, people)
            if not doc["shared_with_me"]:
                moved("trip", [doc])
        if len(people) > MAX_PERSONS:
            raise BadArchive(TOO_BIG)
        plan["people"] = list(people.values())
        places = read("places.json")
        plan["ids"]["place"], plan["ids"]["list"] = _ids(places["places"]), _ids(places["lists"])
        lines += moved("place", places["places"]) + moved("list", places["lists"])
        plan["place_keys"] = [p["place_key"] for p in places["places"]]
        plan["count"]["dismissed"] = sum(p["dismissed"] for p in places["places"])
        del places
        journal = read("journal.json")["entries"]
        plan["ids"]["journal"] = _ids(journal)
        plan["journal_text"] = [journal_text(e) for e in journal]
        lines += moved("journal", journal)
        del journal
        documents = read("documents/index.json")["documents"]
        _check_documents(r, documents, plan)
        lines += moved("document", documents)
        plan["ids"]["capture"], plan["count"]["not_read"] = [], 0
        if "captures.json" in paths:
            captures = read("captures.json")
            plan["ids"]["capture"] = _ids(captures["captures"])
            plan["count"]["not_read"] = _told(captures["not_read"])
            lines += moved("capture", captures["captures"])
        if lines > MAX_ALL_LINES:
            raise BadArchive(TOO_BIG)
        plan["unknown"] = r.unknown
    return plan


def _name(text: str) -> str:
    return " ".join("".join(ch if ch.isprintable() else " " for ch in text).split())[:128].strip()


def _check_trip(doc: dict, path: str, plan: dict, people: dict[str, dict]) -> None:
    if path != f"trips/{doc['id']}.json":
        raise BadArchive(DAMAGED)
    counts = {"items": len(doc["timeline"]), "expenses": len(doc["expenses"]),
              "planned_costs": len(doc["planned_costs"]), "comments": len(doc["my_comments"])}
    head = {"name": _name(doc["name"])[:200], "start": day(doc["start_date"]),
            "end": day(doc["end_date"]), "cancelled": bool(doc["cancelled_at"]), **counts}
    if doc["shared_with_me"] or doc["my_role"] != "owner":
        plan["shared"].append(head)
        return
    n = len(plan["trips"])
    problem = ""
    mine = [p for p in doc["travellers"] if p["is_me"]]
    if len(mine) > 1 or len({p["person"] for p in doc["travellers"]}) != len(doc["travellers"]):
        raise BadArchive(DAMAGED)
    for p in doc["travellers"]:
        name = _name(p["name"])
        if p["is_me"]:
            continue
        if not name:                     # nobody could be asked about them
            problem = "It isn't in the form Run·dere uses"
            continue
        entry = people.setdefault(p["person"], {"person": p["person"], "name": name, "full": False,
                                                "in_household": False, "trips": [],
                                                "origins": claims(p)})
        entry["trips"].append(n)
    totals: dict[str, Decimal] = {}
    for e in doc["expenses"]:
        if e["kind"] == costs.EXPENSE and len(e["amount"]) <= 32:
            totals[e["currency"][:3]] = totals.get(e["currency"][:3], Decimal(0)) + Decimal(e["amount"])
    # The same work the import does, on nobody's rows, so a trip that can't be
    # brought over is named before anything is written.
    refs = {p["ref"]: i for i, p in enumerate(doc["travellers"], start=1)}
    try:
        done = trip_rows(doc, User(id="0" * 36), refs, mine[0]["ref"] if mine else None,
                         lambda kind, origin: None)
        left_out = +done.left_out
    except Unfit as why:
        problem, left_out = str(why), Counter()
    except Exception as ex:              # nothing here can do this; a trip that does stays out
        log.warning("import: a trip couldn't be checked (%s)", type(ex).__name__)
        problem, left_out = "It isn't in the form Run·dere uses", Counter()
    plan["trips"].append({**head, "id": doc["id"], "path": path, "problem": problem,
                          "created": doc["created_at"],
                          "left_out": dict(left_out),
                          "hidden": sum(map(_told, (doc["hidden_costs"] or {}).values())),
                          "totals": {c: str(t) for c, t in totals.items()}})


def _told(count: int) -> int:
    """A number the file only tells the person. Nobody has a million costs."""
    return int(count) if 0 <= count <= 1_000_000 else 0


def _check_documents(r: Reader, rows: list[dict], plan: dict) -> None:
    plan["ids"]["document"] = _ids(rows)
    named = [d["path"] for d in rows if d["path"] is not None]
    # Every stored file is in the index under its own checksum, and nothing else is.
    if (len(set(named)) != len(named)
            or set(named) != {p for p in r.files if _DOCUMENT.fullmatch(p)}
            or any(d["path"] is not None and (
                _DOCUMENT.fullmatch(d["path"])[1] != d["sha256"]
                or r.files[d["path"]]["sha256"] != d["sha256"]) for d in rows)):
        raise BadArchive(DAMAGED)
    plan["count"]["stored"] = len(named)
    # What says how long each is kept (D-196), for the preview.
    plan["documents"] = [[d["id"], _name(d["filename"] or ""), d["trip_id"], d["uploaded_at"]]
                         for d in rows if d["path"] is not None]
    plan["count"]["stored_bytes"] = sum(r.files[p]["bytes"] for p in named)

# --------------------------------------------------------------------------- their own
EXTRACTORS = ("jsonld", "ical", "maps_url", "apple_maps_url", "llm", "manual", "heuristic")


@lru_cache(maxsize=1)
def _payload_schema() -> dict:
    root = Path(__file__).resolve().parent.parent / "schemas" / "travel-item.schema.json"
    return {"$ref": "#/$defs/Payload", "$defs": json.loads(root.read_text(encoding="utf-8"))["$defs"]}


def bad_payload(payload: dict) -> bool:
    from validation import validate_schema
    return bool(validate_schema(payload, _payload_schema()))


def iso(text: str | None) -> str | None:
    try:
        at = datetime.fromisoformat((text or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return at.isoformat() if year_ok(at.isoformat()) else None


def traveller_values(doc: dict) -> dict:
    """The details of a traveller that a person types, held to their columns."""
    values = {"nationality": doc["nationality"], "base_currency": doc["base_currency"],
              "timezone": valid_zone(doc["timezone"]), "notes": doc["notes"],
              "aliases": [a for a in (_name(a) for a in doc["aliases"][:50]) if a] or None}
    if values["nationality"] and not re.fullmatch(r"[A-Z]{2}", values["nationality"]):
        values["nationality"] = None
    values["base_currency"] = _currency(values["base_currency"])
    make(TravelerIdentity, display_name="-", **values)               # the lengths
    return values


def home_rows(rows: list[dict], traveler_id: int) -> list[HomeProfile]:
    out = []
    for h in rows:
        if h["kind"] not in ("residence", "home_airport", "home_region"):
            raise Unfit("It isn't in the form Run·dere uses")
        lat, lon = coordinates(h["lat"], h["lon"])
        within(h["radius_km"], 0, 20_100)                # half-way around the world
        dates = {k: a_day(h[k]) for k in ("effective_from", "effective_to")}
        out.append(make(HomeProfile, traveler_id=traveler_id, lat=lat, lon=lon, **dates,
                        **{k: h[k] for k in ("kind", "label", "iata", "radius_km", "country",
                                             "notes")}))
    return out


def _shaped(value, like):
    """`value` where it has the shape of `like`, what the app itself would store."""
    if isinstance(like, dict):
        value = value if isinstance(value, dict) else {}
        return {k: _shaped(value.get(k, v), v) for k, v in like.items()}
    if isinstance(like, list):
        return [v for v in value if isinstance(v, str)] if isinstance(value, list) else like
    return value if type(value) is type(like) else like


def _profile_values(model, values: dict) -> dict:
    """Someone's preferences as their own form would have saved them. Packing plans
    and Discover read these without looking twice."""
    if model is DiscoveryProfile:
        from app.trips.routes import discovery_values
        out = _shaped(values, discovery_values())
        if out["food"]["budget_ceiling"] not in range(5):
            out["food"]["budget_ceiling"] = 0
        return out
    from app.trips.packing_settings import preference_values, questionnaire_answers
    said = values.get("questionnaire")
    said = _shaped(said, {"style": "", "footwear": "", "clothing": [], "care": [], "tech": [],
                          "gear": [], "bags": {}}) | {"bags": said.get("bags")} \
        if isinstance(said, dict) else {}
    bags = said.get("bags") if isinstance(said.get("bags"), dict) else {}
    answers = questionnaire_answers(**{**said, "bags": {
        k: n for k, n in bags.items() if type(n) is int and 0 <= n < 100}})
    out = preference_values({k: v for k, v in values.items() if isinstance(v, str)})
    saved = values.get("questionnaire_saved_at")
    return {**({"questionnaire": answers, "questionnaire_saved_at": iso(
        saved if isinstance(saved, str) else None)} if answers else {}), **out}


def profile_row(model, doc: dict, traveler_id: int, links: Links):
    return make(model, id=new_id(), traveler_id=traveler_id,
                values=_profile_values(model, links.loose(doc["values"], {}) or {}),
                created_at=when(doc["created_at"]), updated_at=when(doc["updated_at"]))
