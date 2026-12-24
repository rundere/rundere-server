"""An invented account with something in every part of an archive (SPEC-13 §2.4).

`fill(session)` uses only what the 5.2.1 models have, plus what was added since where
the models have it, so the same code made tests/data/archive-5.2.1.zip:

    git archive v5.2.1 | tar -x -C <a new folder>; copy this file into its tests/, and
    build `fill`'s account there with app/archive.py.

Everyone and everything in it is made up (AGENTS.md, house rule 8).
"""
import hashlib
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy.orm.attributes import flag_modified

from app import models as m
from app.config import settings
from app.trips.packing_settings import preference_values, questionnaire_answers
from app.trips.routes import discovery_values
from planning import catalog

AT = datetime(2030, 11, 5, 8, 15, tzinfo=timezone.utc)
LATER = datetime(2030, 12, 1, 18, 45, tzinfo=timezone.utc)
PDF = b"%PDF-1.4\n% an invented ticket for Kelp Ferries\n%%EOF\n"
PAYLOAD = {"item_type": "flight", "booking_status": "confirmed", "booking_reference": "KELP42",
           "title": "Flight to Tromso", "flight": {
               "flight_number": "12", "marketing_carrier": {"name": "Kelp Air", "iata": "KF"},
               **{end: {"place": {"raw": code, "iata": code},
                        "time": {"local": f"2031-06-01T{hour}:00:00", "precision": "datetime"}}
                  for end, code, hour in (("departure", "OSL", "09"), ("arrival", "TOS", "11"))}}}


def new(model, **values):
    """A row, without the columns this version's model doesn't have yet."""
    return model(**{k: v for k, v in values.items() if hasattr(model, k)})


def _packing():
    q = catalog.QUESTIONNAIRE
    return {"questionnaire": questionnaire_answers(
                style=sorted(q["style"])[0], footwear=sorted(q["footwear"])[0],
                bags={"daypack": 1}),
            "questionnaire_saved_at": AT.isoformat(), **preference_values({})}


def fill(s, prefix="awx"):
    """Returns the account's username. Its owner is Rowan Vale."""
    stamps = {"created_at": AT, "updated_at": LATER}

    def add(row):
        s.add(row)
        s.flush()
        return row

    def account(name, person):
        t = add(new(m.TravelerIdentity, display_name=person, kind="guest"))
        return add(new(m.User, username=f"{prefix}-{name}", auth_source="local",
                       email=f"{prefix}-{name}@example.test", traveler_id=t.id))
    user, friend = account("rowan", "Rowan Vale"), account("ines", "Ines Falk")
    uid, me = user.id, s.get(m.TravelerIdentity, user.traveler_id)
    me.nationality, me.base_currency, me.timezone = "NZ", "NZD", "Pacific/Auckland"
    me.aliases, me.notes = ["VALE/ROWAN MX"], "Window seat"
    user.ui_theme, user.theme_every, user.scenery = "random", "week", False
    add(new(m.HomeProfile, traveler_id=me.id, kind="residence", label="Kelp Lane 4", lat=-36.85,
            lon=174.76, country="NZ", effective_from="2029-01-01"))
    add(new(m.HomeProfile, traveler_id=me.id, kind="home_airport", label="Auckland", iata="AKL"))
    add(new(m.DiscoveryProfile, traveler_id=me.id, values=discovery_values(
        dietary=["vegetarian"], budget=2, notes="No early starts"), **stamps))
    add(new(m.PackingProfile, traveler_id=me.id, values=_packing(), **stamps))

    # A child whose details they entered, and a friend who is only a name.
    child = add(new(m.TravelerIdentity, display_name="Wren Vale", owner_id=uid, kind="guest",
                    generic=False, nationality="NZ", aliases=["VALE/WREN MISS"]))
    add(new(m.HomeProfile, traveler_id=child.id, kind="residence", label="Kelp Lane 4",
            lat=-36.85, lon=174.76, country="NZ"))
    add(new(m.DiscoveryProfile, traveler_id=child.id, values=discovery_values(allergies="nuts"), **stamps))
    add(new(m.PackingProfile, traveler_id=child.id, values=_packing(), **stamps))
    otis = add(new(m.TravelerIdentity, display_name="Otis Brandt", owner_id=uid, kind="guest",
                   generic=True))

    bag = add(new(m.Bag, user_id=uid, label="Blue duffel", kind="backpack", capacity=40, **stamps))
    coat = add(new(m.InventoryItem, user_id=uid, label="Rain coat", category="clothing",
                   type_key="rain_jacket", tags=["wet"], quantity=1, notes="In the hall",
                   reorder_url="https://shop.example.com/coat", **stamps))
    tpl = add(new(m.PackingTemplate, user_id=uid, type_key="hiking", name="Hut walk", **stamps))
    add(new(m.PackingTemplateItem, template_id=tpl.id, inventory_item_id=coat.id, quantity=2))

    # Their own trip, with everything on it.
    trip = add(new(m.Trip, name="Lofoten by ferry", owner_id=uid, start_date="2031-06-01",
                   end_date="2031-06-12", notes="Bring the *good* tent", expense_currency="NZD",
                   source="manual", **stamps))
    for t in (me, child, otis):
        add(new(m.TripTraveler, trip_id=trip.id, traveler_id=t.id))
    dinner = add(new(m.TripActivity, trip_id=trip.id, type="dining", starts_at="2031-06-02T19:00",
                     values={"when": "2031-06-02T19:00", "name": "Kelp House",
                             "mapLink": "https://maps.example.com/kelp"},
                     geo={"points": [{"role": "place", "label": "Kelp House", "lat": 68.2,
                                      "lon": 14.5, "source": "photon", "address": "Quay 1"}],
                          "complete": True, "key": "old", "at": AT.isoformat()}, **stamps))
    add(new(m.TripActivityTraveler, activity_id=dinner.id, traveler_id=otis.id))
    hotel = add(new(m.TripActivity, trip_id=trip.id, type="lodging", starts_at="2031-06-01",
                    values={"when": "2031-06-01", "endWhen": "2031-06-04",
                            "name": "Rorbu Inn"}, **stamps))
    hotel.proposed_start = hotel.proposed_end = hotel.proposed_at = hotel.proposed_by = None
    flag_modified(hotel, "updated_at")
    add(new(m.TripActivity, trip_id=trip.id, type="note", starts_at="",
            values={"title": "Ask Otis about the kayak"}, proposed_start="2031-06-05T10:00",
            proposed_by=uid, proposed_at=AT, **stamps))
    add(new(m.TripActivity, trip_id=trip.id, type="note", starts_at="",
            values={"title": "Whale trip"}, cancelled_at=AT, cancelled_by=uid,
            cancel_reason="Fog", **stamps))
    planned = add(new(m.TripBudgetItem, trip_id=trip.id, owner_id=uid, title="Cabin", amount="900.00",
                      currency="NOK", status="kept", category="lodging", start_date="2031-06-01",
                      end_date="2031-06-04", due_on="2031-05-01", activity_id=hotel.id,
                      sources=[{"url": "https://inn.example.com", "title": "Rorbu Inn"}], **stamps))
    for t in (me, otis):
        add(new(m.TripBudgetTraveler, budget_item_id=planned.id, traveler_id=t.id))
    for title, amount, currency, payer, shares, extra in (
            ("Dinner", "100.01", "NOK", me, (("33.34", me), ("33.34", child), ("33.33", otis)),
             {"activity_id": dinner.id, "rate": "0.163500", "rate_source": "manual",
              "rate_date": "2031-06-02"}),
            ("Cabin", "2750", "JPY", otis, (("1375", me), ("1375", otis)),
             {"budget_item_id": planned.id, "split": "exact", "place_lat": 68.2,
              "place_lon": 14.5, "place_label": "Rorbu Inn"}),
            ("Tent pegs", "12.345", "TND", me, (("12.345", me),), {})):
        e = add(new(m.TripExpense, trip_id=trip.id, owner_id=uid, title=title, amount=amount,
                    currency=currency, payer_id=payer.id, spent_on="2031-06-02", category="food",
                    **stamps, **extra))
        for share, t in shares:
            add(new(m.TripExpenseShare, expense_id=e.id, traveler_id=t.id, amount=share))
        if title == "Dinner":
            add(new(m.TripExpenseComment, expense_id=e.id, trip_id=trip.id, author_id=uid,
                    body="Otis owes the tip", created_at=LATER))
    paid = add(new(m.TripExpense, trip_id=trip.id, owner_id=uid, kind="settlement", title="",
                   amount="33.33", currency="NOK", payer_id=otis.id, spent_on="2031-06-13", **stamps))
    add(new(m.TripExpenseShare, expense_id=paid.id, traveler_id=me.id, amount="33.33"))
    add(new(m.TripRate, trip_id=trip.id, currency="NOK", quote="NZD", rate_date="2031-06-02",
            rate="0.163500", as_of="2031-06-02", source="manual", fetched_at=AT))
    finding = add(new(m.DiscoveryFinding, trip_id=trip.id, user_id=uid, topic="food", scope="place",
                      place_key="svolvaer", status="approved", body_md="Try the *stockfish*",
                      data={"tips": ["Book early"]}, confidence=0.8, resolver="agent",
                      sources=[{"url": "https://food.example.com", "title": "Food"}],
                      generated_at=AT))
    add(new(m.DiscoveryItem, finding_id=finding.id, trip_id=trip.id, user_id=uid, topic="food",
            place_key="svolvaer", kind="food", name="Kelp House", website="https://kelp.example.com",
            what_to_get="Soup", activity_id=dinner.id, origin="agent", extra={"rank": 1}, **stamps))
    add(new(m.DiscoveryExclusion, trip_id=trip.id, user_id=uid, place_key="bodo"))
    plan = add(new(m.PackingPlan, trip_id=trip.id, user_id=uid, status="done",
                   archetypes=[{"id": tpl.id, "label": tpl.name, "suggested": True}],
                   manual_archetypes=[tpl.id], bag_ids=[bag.id],
                   context={"nights": 11}, warnings=["Rain likely"],
                   tasks=[{"do": "laundry", "note": "Dry the tent"}], generated_at=AT, finished_at=AT))
    for label, where, item in (("Rain coat", bag.id, coat.id), ("Socks", "carry_on", None)):
        add(new(m.PackingItem, plan_id=plan.id, trip_id=trip.id, user_id=uid, label=label,
                item_key=f"inv:{item}" if item else "clothing:socks", category="clothing", quantity=2, bag=where,
                status="packed", source="rule", inventory_item_id=item, **stamps))
    add(new(m.Trip, name="A plan with nothing on it", owner_id=uid, cancelled_at=AT,
            cancelled_by=uid, cancel_reason="No leave", source="manual", **stamps))

    # A friend's trip they are on, with one cost of their own there.
    shared = add(new(m.Trip, name="Ines's birthday", owner_id=friend.id, start_date="2031-09-01",
                     end_date="2031-09-03", **stamps))
    for tid in (me.id, friend.traveler_id):
        add(new(m.TripTraveler, trip_id=shared.id, traveler_id=tid))
    cake = add(new(m.TripExpense, trip_id=shared.id, owner_id=uid, title="Cake", amount="30.00",
                   currency="EUR", payer_id=me.id, spent_on="2031-09-02", **stamps))
    add(new(m.TripExpenseShare, expense_id=cake.id, traveler_id=me.id, amount="30.00"))

    place = add(new(m.SavedPlace, owner_id=uid, place_key="google:kelp-house", name_key="kelp house",
                    name="Kelp House", status="filed", lat=68.2, lon=14.5, address="Quay 1",
                    category="food", activity_type="dining", provider="google", priority="must",
                    source_url="https://maps.example.com/kelp", notes="Sit outside", **stamps))
    gone = add(new(m.SavedPlace, owner_id=uid, place_key="other:gull-bar", name_key="gull bar",
                   name="Gull Bar", status="dismissed", activity_type="dining", provider="other",
                   priority="someday", **stamps))
    add(new(m.SavedPlaceFiling, owner_id=uid, place_id=place.id, trip_id=trip.id,
            activity_id=dinner.id, created_at=AT))
    lst = add(new(m.PlaceList, owner_id=uid, name="North", description="One day", position=1, **stamps))
    for n, p in enumerate((place, gone)):
        add(new(m.PlaceListMember, owner_id=uid, list_id=lst.id, place_id=p.id, position=n,
                added_at=AT))
    first = add(new(m.JournalEntry, owner_id=uid, entry_date="2031-06-02", captured_at=LATER,
                    captured_tz="Europe/Oslo", trip_id=trip.id, body="Rain, then *light*",
                    values={"mood": "calm"}, place_lat=68.2, place_lon=14.5,
                    place_label="Svolvaer", **stamps))
    add(new(m.JournalEntry, owner_id=uid, entry_date="2031-06-03", captured_at=LATER,
            body="The same again", duplicated_from=first.id, **stamps))
    add(new(m.JournalEntry, owner_id=uid, entry_date="2031-09-02", captured_at=LATER,
            trip_id=shared.id, body="Cake for Ines", **stamps))

    sha = hashlib.sha256(PDF).hexdigest()
    folder = Path(settings.documents_dir) / uid
    folder.mkdir(parents=True, exist_ok=True)
    (folder / sha).write_bytes(PDF)
    add(new(m.Document, owner_id=uid, sha256=sha, content_type="application/pdf",
            size_bytes=len(PDF), filename="ferry ticket.pdf", source="upload", trip_id=trip.id,
            created_at=AT))
    add(new(m.Document, owner_id=uid, sha256="a" * 64, content_type="text/calendar", size_bytes=9,
            filename="old.ics", source="upload", purged_at=LATER, created_at=AT))
    add(new(m.TravelItem, owner_id=uid, item_type="flight", schema_version="1.5.0",
            canonical_key=f"{prefix}-kf12", trip_id=trip.id,
            source={"type": "email", "ref": "x", "received_at": "2030-11-05T08:15:00+00:00"},
            extraction={"extractor": "llm", "confidence": 0.7, "payload": PAYLOAD},
            status={"extract": "ok", "resolve": "needs_review", "airtrail": "pending"},
            review={"required": True, "reasons": ["low_confidence"]}, revision={"field_locks": ["/title"]}, **stamps))
    s.commit()
    return user.username
