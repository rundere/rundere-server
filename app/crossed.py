"""Run·dere — what crossed accounts before D-270 (`python -m app.cli check-crossed`).

Before D-270, processing and logging could match one person's capture with
another's. This looks for what that may have left behind. It is read-only, and
it can't tell a mistake from a choice: companions who meant to share a trip look
the same. So it lists cases for the trip's owner to judge, by id and username
only, because the operator has no business reading people's trips (D-211).
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from app import scope
from app.models import TravelerIdentity, TravelItem, Trip, TripTraveler, User
from resolve.identity import Identity, match_identity


def find(session: Session) -> dict[str, list[tuple]]:
    """`filed`: (trip id, owner id, capturer id): someone else's journey, grouped
    into this trip by its dates. `named`: (trip id, owner id, account id): an
    account on the roster whose name is on a flight filed there. `unlogged`:
    (item id, owner id, other owner id): a booking matched to another person's."""
    items = session.query(TravelItem).filter(TravelItem.owner_id.isnot(None)).all()
    owner_of = {i.id: i.owner_id for i in items}
    trips = {t.id: t for t in session.query(Trip).filter(Trip.owner_id.isnot(None))}
    minted = {(i.resolution or {}).get("yonder_trip_id"): i.owner_id for i in items
              if (i.resolution or {}).get("yonder_trip_id")}

    filed, named, unlogged = set(), set(), []
    names: dict[str, set[str]] = {}             # trip id -> passenger names on its flights
    for i in items:
        prior = (i.revision or {}).get("prior_item_id")
        if prior in owner_of and owner_of[prior] != i.owner_id:
            unlogged.append((i.id, i.owner_id, owner_of[prior]))
        trip = trips.get(i.trip_id)
        if trip is None:
            continue
        # Joined by the shared journey dates to a trip another person's capture
        # made, not picked by hand.
        if (i.owner_id != trip.owner_id and minted.get(trip.id) not in (None, i.owner_id)
                and (i.resolution or {}).get("mint_group")
                and not (i.review or {}).get("trip_pinned")):
            filed.add((trip.id, trip.owner_id, i.owner_id))
        payload = (i.extraction or {}).get("payload") or {}
        if payload.get("item_type") == "flight":
            names.setdefault(trip.id, set()).update(
                t["raw_name"] for t in payload.get("travelers") or [] if t.get("raw_name"))

    on_roster = (session.query(TripTraveler.trip_id, User.id, TravelerIdentity)
                 .join(User, User.traveler_id == TripTraveler.traveler_id)
                 .join(TravelerIdentity, TravelerIdentity.id == TripTraveler.traveler_id)
                 .filter(scope.open_roster()).all())
    for trip_id, user_id, who in on_roster:
        trip = trips.get(trip_id)
        if trip is None or user_id == trip.owner_id:
            continue
        me = [Identity(id=str(who.id), display_name=who.display_name, kind=who.kind,
                       aliases=tuple(who.aliases or []))]
        if any(match_identity(n, me)[0] for n in names.get(trip_id, ())):
            named.add((trip_id, trip.owner_id, user_id))
    return {"filed": sorted(filed), "named": sorted(named - filed), "unlogged": sorted(unlogged)}


def report(session: Session) -> str:
    found = find(session)
    who = {u.id: u.username for u in session.query(User)}

    def name(uid):
        return who.get(uid, "(deleted account)")

    out = ["check-crossed: nothing is changed."]
    out.append(f"\n{len(found['filed'])} trip(s) hold someone else's flights, grouped by dates. "
               "Unless they travel together, the trip's owner should remove that person "
               "under Who's traveling and delete their flights:")
    out += [f"  trip {t}: owner {name(o)}, also holds {name(c)}'s" for t, o, c in found["filed"]]
    out.append(f"\n{len(found['named'])} account(s) are on someone's trip and named on a flight "
               "there. Expected for companions; otherwise the owner should remove them:")
    out += [f"  trip {t}: owner {name(o)}, on it {name(u)}" for t, o, u in found["named"]]
    out.append(f"\n{len(found['unlogged'])} booking(s) were matched to another person's copy and "
               "may be missing from their own trip. `python -m app.cli resolve --redo` "
               "matches them again; their owners then approve and log them as usual:")
    out += [f"  capture {i}: {name(o)}'s, matched to {name(p)}'s"
            for i, o, p in found["unlogged"]]
    return "\n".join(out)
