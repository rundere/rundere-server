"""Run·dere — the places a person plans for on a trip on another server (SPEC-14 §7, D-297).

On a trip of this server, Discover and packing find the places in the timeline. On a linked
one the timeline's words are the host's, and they go to no geocoder, search, model or weather
service. So the person says where they are going:

- **They type it.** Only what they typed is looked up.
- **Or they tap a suggestion.** It is offered when a word of the host's *is* an airport code or
  a city in the bundled airport table, and what is used from then on is that table's entry.

They also say which dates a model may be told: the trip's own are the host's. Weather gets the
trip's dates, as dates.

Kept on the link (`linked_trips.places`), so it goes with the copy. Only the person themself
sets it: an assistant has read the host's words and could pass them on.
"""
from __future__ import annotations

from datetime import date
from functools import lru_cache

from sqlalchemy.orm import Session

from app import linked_trips, scope
from app.models import TripActivity
from discover.places import DerivedLocations, DerivedPlace, _extract
from resolve import airports

MAX_PLACES = 20
MAX_TYPED = 200
MAX_OFFERED = 12


class NotFound(Exception):
    """Told to the person."""


@lru_cache(maxsize=1)
def _cities() -> dict[str, list]:
    """{city: one airport for each country that has a city of that name}."""
    out: dict[str, dict] = {}
    for a in airports.bundled().values():
        if a.municipality and a.country:
            out.setdefault(a.municipality, {}).setdefault(a.country, a)
    return {name: list(by.values()) for name, by in out.items()}


def _entry(a) -> dict:
    return {"country": a.country.upper(), "city": a.municipality, "region": None,
            "lat": a.lat, "lon": a.lon}


def _matches(text: str) -> list[dict]:
    """The table's entries that this text is, letter for letter."""
    a = airports.lookup(text) if text.isalpha() and text.isupper() and len(text) in (3, 4) else None
    return [_entry(a)] if a is not None and a.municipality and a.country else [
        _entry(c) for c in _cities().get(text, [])[:3]]


def _place(e: dict) -> DerivedPlace:
    p = DerivedPlace(country=e["country"], city=e["city"], lat=e["lat"], lon=e["lon"],
                     region=e.get("region"))
    p.provenance.append({"activity_id": None, "activity_type": "you", "field": "added",
                         "raw": p.label})
    if p.lat is not None and p.lon is not None:
        p.points.append((p.lat, p.lon))
    return p


def _kept(link) -> dict:
    return (link.places if link is not None else None) or {}


def derived(session: Session, trip) -> DerivedLocations | None:
    """The places Discover and packing work with on a linked trip, or None for one of this
    server's own, where they are found in the timeline."""
    if not scope.is_linked(trip):
        return None
    return DerivedLocations([_place(e) for e in _kept(linked_trips.of(session, trip)).get(
        "places", [])], [])


def dates(session: Session, trip) -> tuple[str | None, str | None]:
    """The dates a model may be told."""
    kept = _kept(linked_trips.of(session, trip))
    return kept.get("start"), kept.get("end")


def offered(session: Session, trip) -> list[dict]:
    """[{key, label}]: what in the copy is a place in the table and isn't chosen yet."""
    chosen = {p.place_key for p in derived(session, trip).places}
    out: dict[str, str] = {}
    for a in session.query(TripActivity).filter_by(trip_id=trip.id).order_by(
            TripActivity.starts_at, TripActivity.id):
        for ref in _extract(a):
            for text in (ref.raw, ref.geo.get("city")):
                for e in _matches(text.strip()) if isinstance(text, str) else ():
                    p = _place(e)
                    if p.place_key not in chosen:
                        out.setdefault(p.place_key, p.label)
    return [{"key": k, "label": v} for k, v in list(out.items())[:MAX_OFFERED]]


def _typed(text: str, geocoder) -> dict | None:
    code = _matches(text.upper()) if len(text) in (3, 4) and text.isupper() else []
    if code:
        return code[0]
    found = geocoder.geocode_freeform(text)
    if found is not None and found.country:
        return {"country": found.country.upper(), "city": found.city,
                "region": getattr(found, "region", None), "lat": found.lat, "lon": found.lon}
    known = _matches(text)                       # no geocoder, or it knows nothing by that name
    return known[0] if len(known) == 1 else None


def _save(session: Session, trip, change) -> None:
    link = linked_trips.of(session, trip)
    if link is None:
        return
    kept = {"places": [], "start": None, "end": None, **_kept(link)}
    link.places = {**kept, **change(kept)}
    session.commit()


def add(session: Session, trip, geocoder, *, typed: str = "", key: str = "") -> None:
    """A suggestion by its key, which is looked up in the table, or what they typed."""
    if key:
        country, _, city = key.partition(":")
        entry = next((_entry(a) for a in _cities().get(city, []) if a.country == country), None)
    else:
        entry = _typed(" ".join(typed.split())[:MAX_TYPED], geocoder) if typed.strip() else None
    if entry is None:
        raise NotFound("That place wasn't found. Try a city with its country, like “Lisbon, "
                       "Portugal”.")
    place_key = _place(entry).place_key

    def change(kept):
        others = [e for e in kept["places"] if _place(e).place_key != place_key]
        if len(others) >= MAX_PLACES:
            raise NotFound(f"A trip can have {MAX_PLACES} places.")
        return {"places": [*others, entry]}
    _save(session, trip, change)


def remove(session: Session, trip, place_key: str) -> None:
    _save(session, trip, lambda kept: {"places": [
        e for e in kept["places"] if _place(e).place_key != place_key]})


def set_dates(session: Session, trip, start: str, end: str) -> None:
    """Both, or neither: empty takes them back."""
    try:
        first, last = date.fromisoformat(start), date.fromisoformat(end)
    except ValueError:
        if start or end:
            raise NotFound("Give both dates.") from None
        first = last = None
    if first and last < first:
        raise NotFound("The last day is before the first.")
    _save(session, trip, lambda kept: {"start": first and first.isoformat(),
                                       "end": last and last.isoformat()})


def bare(activities) -> list:
    """The host's items for the packing rules: what kind each is and when, no words and no
    pins."""
    from types import SimpleNamespace
    return [SimpleNamespace(id=a.id, type=a.type, starts_at=a.starts_at, geo=None, values={
        k: v for k in ("when", "endWhen") if (v := (a.values or {}).get(k))}) for a in activities]
