"""The trip map (SPEC-8 §17, D-256, YONDER-413): a trip's timeline as map data.

One builder for the web's Map tab and `GET /api/v1/trips/{id}/map`. It reads
only what locating already stored on each item (`TripActivity.geo`,
app/trips/geo.py), so opening a map never geocodes or routes (rule 5). The
colours are the PDF map's (`maps.KIND_COLOURS`) and so is the choice of what is
a line and what is a pin (`pdf._add_maps`), so the two read the same.

- **features**: what is drawn. Flights are great-circle arcs with a pin at each
  airport; road trips follow their stored route; other travel, and a road trip
  no router answered, is a dashed straight line through its stops; everything
  else is one pin.
- **unplaced**: the side panel. Items with no date yet (D-210) and items with
  no pin, each once. Notes are never on the map.
- **kinds**: one toggle each (owner, 2026-11-25: no date filter). What a person
  turns off is saved as `users.trip_map_hidden`, so a kind added later starts
  out shown.
"""
from __future__ import annotations

from app.trips import maps
from app.trips import types as activity_types

# The four toggles (owner, 2026-11-24), in the order shown. Every locatable type
# belongs to exactly one; dining sits with events & activities (§17; owner,
# 2026-11-29: no fifth toggle).
KINDS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("flights", "Flights", ("flight",)),
    ("stays", "Stays", ("lodging",)),
    ("activities", "Events & activities", ("event", "tour", "dining")),
    ("travel", "Road trips & travel", ("drive", "train", "taxi", "carRental", "cruise")),
)
KIND_KEYS = frozenset(k for k, _, _ in KINDS)
_KIND_OF = {t: k for k, _, types in KINDS for t in types}
_LINE_TYPES = {"drive", "train", "taxi", "carRental", "cruise"}
_NEVER = {"note"}                 # reference text, never a place (as Next up, D-172)
# SPEC-8 §16.2 (D-252): the editors' "show proposals" layer. Not a kind — a
# proposed flight is still a flight — but it's switched off and remembered
# with the kinds, in the same saved list.
PROPOSALS = "proposals"
HIDE_KEYS = KIND_KEYS | {PROPOSALS}


def kind_of(atype: str) -> str:
    """The toggle an item type belongs to. An unknown type (an old row) is an
    activity rather than vanishing from the map."""
    return _KIND_OF.get(atype, "activities")


def clean_hidden(raw) -> list[str]:
    """Stored or sent kinds, reduced to known ones, in toggle order, then the
    proposals layer (§16.2) if it was switched off."""
    got = set(raw or []) if isinstance(raw, (list, tuple, set)) else set()
    return [k for k, _, _ in KINDS if k in got] + ([PROPOSALS] if PROPOSALS in got else [])


def kinds_out() -> list[dict]:
    """The toggles with the colour of their first type (the PDF legend's)."""
    return [{"key": k, "label": label,
             "colour": maps.KIND_COLOURS.get(types[0], maps.DEFAULT_COLOUR)}
            for k, label, types in KINDS]


def unwrap(line: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """A line whose longitudes never jump by more than 180°: an arc over the
    date line runs on past ±180 instead of crossing the whole map (Leaflet and
    the apps draw the raw numbers)."""
    out: list[tuple[float, float]] = []
    for lat, lon in line:
        if out:
            prev = out[-1][1]
            while lon - prev > 180:
                lon -= 360
            while lon - prev < -180:
                lon += 360
        out.append((lat, lon))
    return out


def _pairs(line) -> list[list[float]]:
    return [[round(lat, 5), round(lon, 5)] for lat, lon in line]


def _pins(points: list[dict], *, airports: bool) -> list[dict]:
    out = []
    for p in points:
        label = (p.get("label") or "").strip()
        if airports:                      # only a real code, as the PDF does
            label = label.upper() if label.isalpha() and len(label) <= 4 else ""
        out.append({"lat": p["lat"], "lon": p["lon"], "role": p.get("role") or "place",
                    "label": label})
    return out


def _line(a, points: list[dict]) -> dict | None:
    """The drawn line of a flight or a journey, or None when it has one end."""
    if len(points) < 2:
        return None
    if a.type == "flight":
        f, t = points[0], points[-1]
        arc = maps.great_circle((f["lat"], f["lon"]), (t["lat"], t["lon"]))
        return {"points": _pairs(unwrap(arc)), "dashed": False}
    if a.type == "drive":
        enc = ((a.geo or {}).get("route") or {}).get("polyline")
        if enc:
            from resolve.routing import decode_polyline
            try:
                return {"points": _pairs(unwrap(decode_polyline(enc, 6))), "dashed": False}
            except Exception:             # a damaged polyline: fall back to the stops
                pass
    return {"points": _pairs(unwrap([(p["lat"], p["lon"]) for p in points])), "dashed": True}


def build(activities, proposals_shown: bool = False) -> dict:
    """{features, unplaced} for a trip's timeline items, in timeline order.

    `starts_at`/`ends_at` are the firm times. With `proposals_shown` (the
    trip's editors, §16.2) each item also says whether it's a proposal and
    carries its proposed times, and a proposal with a proposed date isn't
    "no date": it's drawn, in the proposals layer. For anyone else those fields
    are null and a pure proposal never reaches here (scope.visible_activities)."""
    from app.trips import proposals
    features, unplaced = [], []
    at = proposals.shown_start if proposals_shown else (lambda a: a.starts_at or "")
    for a in sorted(activities, key=lambda a: (not at(a), at(a))):
        if a.type in _NEVER:
            continue
        v = a.values or {}
        t = activity_types.get_type(a.type)
        points = [p for p in ((a.geo or {}).get("points") or [])
                  if p.get("lat") is not None and p.get("lon") is not None]
        base = {"id": a.id, "type": a.type, "type_label": t.label,
                "kind": kind_of(a.type), "title": t.title(v) or t.label,
                "subtitle": t.subtitle(v) or None,
                "starts_at": a.starts_at or None, "ends_at": v.get("endWhen") or None,
                "plan_status": proposals.plan_status(a) if proposals_shown else None,
                "proposed_starts_at": a.proposed_start if proposals_shown else None,
                "proposed_ends_at": a.proposed_end if proposals_shown else None}
        if not at(a) or not points:
            unplaced.append({**base, "no_date": not at(a), "no_pin": not points})
        if not points:
            continue
        line = _line(a, points) if (a.type == "flight" or a.type in _LINE_TYPES) else None
        if line is None and a.type not in ("flight", *_LINE_TYPES):
            points = points[:1]           # a place is one pin
        features.append({**base,
                         "colour": maps.KIND_COLOURS.get(a.type, maps.DEFAULT_COLOUR),
                         "pins": _pins(points, airports=a.type == "flight"),
                         "line": line})
    return {"features": features, "unplaced": unplaced}


def trip_map(session, trip, user=None) -> dict:
    """Everything the Map tab and the apps need for `trip`. The caller has
    already checked the person may view it (`scope.require_trip`)."""
    from app.models import TripActivity
    # D-252: a viewer never sees a pure proposal, nor a firm item's proposed
    # time. Editors get the proposals as a layer they can switch off (§16.2,
    # `proposals` true); undated ones stay in the side panel (owner, 2026-11-25).
    from app import scope
    from app.trips import proposals
    acts = scope.visible_activities(
        session, user, trip,
        session.query(TripActivity).filter(TripActivity.trip_id == trip.id).all())
    acts = proposals.active(acts)               # D-268: a cancelled item isn't on the map
    sees = scope.sees_proposals(session, user, trip)
    hidden = clean_hidden(getattr(user, "trip_map_hidden", None)) if user else []
    return {"trip_id": trip.id, "kinds": kinds_out(), "hidden": hidden,
            "proposals": sees, **build(acts, proposals_shown=sees)}
