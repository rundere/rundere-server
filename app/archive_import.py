"""Run·dere — bringing a person's archive into their account (SPEC-13 §7, D-275).

app/archive_rows.py reads the file and turns it into rows; this module decides which
of them this person gets, and writes them. app/import_jobs.py runs it in the
background and app/import_routes.py is its pages.

    Here(...)                which of it this person already has, or had
    offer(...)               the choices the preview puts to them
    run(...)                 the import, a transaction per trip

**What it can never do.** Every row it makes carries the importer's own id, or is
a person without a login that they own. The file's ids, names, `my_role`,
`is_admin`, household and server id are claims: they decide what is shown and what
is skipped, and never which account or existing row is written to. The one way an
existing row changes is a value the person chose in the preview, on their own
traveller or a person of theirs, or an empty link to a trip this import made.

**What it never touches.** Nothing is looked up, geocoded, sent or mailed, and no AI
runs: rows are written here directly instead of through the services a page uses,
which do some of that. Nobody's yes to sharing preferences is written (D-289).

**Again.** `origins` remembers each row's id on the server it came from, so a second
import adds nothing, whatever was edited here since, and what they deleted stays
deleted unless they ask (§7.4). The kinds `trip` and `activity` are the trip
file's own (D-276), so a trip that came as a file isn't doubled by an archive.
"""
from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app import authn, scope, server_identity, themes
from app import documents as documents_svc
from app import places as places_svc
from app.archive_read import MB, Reader
from app.archive_rows import (EXTRACTORS, UUID, Links, TripRows, Unfit, a_day, bad_payload,
                              coordinates, home_rows, iso, make, new_id, one_of, place_columns,
                              profile_row, traveller_values, trip_rows, when)
from app.clock import valid_zone
from app.models import (AccountEvent, Bag, DiscoveryProfile, Document, HomeProfile, InventoryItem,
                        JournalEntry, Origin, PackingProfile, PackingTemplate, PackingTemplateItem,
                        PlaceList, PlaceListMember, SavedPlace, SavedPlaceFiling, TravelerIdentity,
                        TravelItem, Trip, TripActivity, TripTraveler, User)
from app.trip_file import VIA, _free_name, own_people
from app.trip_outgoing import day
from app.trips import proposals, who
from app.trips.types import TRIP_ACTIVITY_TYPES

CHUNK = 500                              # rows in one transaction, outside a trip


# --------------------------------------------------------------------------- what is here already
# kind -> (model, whose it is). `person` and `activity` are looked up apart.
_KINDS = {"trip": (Trip, Trip.owner_id), "place": (SavedPlace, SavedPlace.owner_id),
          "list": (PlaceList, PlaceList.owner_id), "journal": (JournalEntry, JournalEntry.owner_id),
          "document": (Document, Document.owner_id), "capture": (TravelItem, TravelItem.owner_id),
          "inventory": (InventoryItem, InventoryItem.user_id),
          "template": (PackingTemplate, PackingTemplate.user_id), "bag": (Bag, Bag.user_id)}
ME = "me"                                # origins.kind of "their own profile came over once"


_MANY = "\0many"                         # no name holds this


def _person_id(name: str) -> str:
    """People have no id outside their server, so a name stands in for one."""
    return hashlib.sha256(name.casefold().encode("utf-8")).hexdigest()


class Here:
    """What of an archive this person already has. Every answer is about rows of
    their own: an id that belongs to someone else here gets the same answer as
    one that belongs to nobody."""

    def __init__(self, session: Session, user: User, server_id: str, ids: dict[str, list[str]]):
        self.server_id = server_id
        self._was: dict[tuple[str, str], list[tuple[str, str]]] = {}
        for kind, origin, server, local in session.query(
                Origin.kind, Origin.origin_id, Origin.server_id, Origin.local_id).filter(
                Origin.user_id == user.id, Origin.via == VIA):
            self._was.setdefault((kind, origin), []).append((server, local))
        self._alive = {kind: {i for (i,) in session.query(model.id).filter(owner == user.id)}
                       for kind, (model, owner) in _KINDS.items()}
        self._alive["activity"] = {i for (i,) in session.query(TripActivity.id).join(
            Trip, Trip.id == TripActivity.trip_id).filter(Trip.owner_id == user.id)}
        # Their own server's archive: what isn't here any more, they deleted. One
        # from before 5.3 doesn't say, but its ids do.
        self.same = server_id == server_identity.server_id() or (not server_id and any(
            i in self._alive[kind] for kind, rows in ids.items() for i in rows if UUID.fullmatch(i)))

    def find(self, kind: str, origin: str) -> tuple[str | None, bool]:
        """(their row for it, whether they had one that is gone)."""
        random = UUID.fullmatch(origin) is not None
        was = [local for server, local in self._was.get((kind, origin), [])
               # An archive from before 5.3 has no server id. A uuid is enough.
               if server == self.server_id or random and "" in (server, self.server_id)]
        alive = self._alive.get(kind, set())
        for local in was:
            if local in alive:
                return local, False
        if random and origin in alive:
            return origin, False
        return None, bool(was) or self.same

    def person(self, name: str) -> str | None:
        """The traveller an earlier import made for this name."""
        return next((local for server, local in self._was.get(("person", _person_id(name)), [])
                     if server == self.server_id), None)

    def profile_came(self) -> bool:
        return any(server == self.server_id for server, _ in self._was.get((ME, ME), []))

    def added(self, kind: str, origin: str, local: str) -> None:
        self._was.setdefault((kind, origin), []).insert(0, (self.server_id, local))
        self._alive.setdefault(kind, set()).add(local)

    def alive(self, kind: str, local: str) -> bool:
        return local in self._alive.get(kind, set())


class Maps:
    """The archive's ids as rows here: those found, and those made as it goes."""

    def __init__(self, here: Here | None = None):
        self._here = here

    def get(self, kind: str, origin: str | None) -> str | None:
        if origin is None or self._here is None:
            return None
        return self._here.find(kind, origin)[0]


def candidates(session: Session, user: User) -> dict[str, TravelerIdentity]:
    """Their people a name in the file could be: their own, and those of the
    household they manage. Never anyone with a login (D-199)."""
    out = own_people(session, user)
    for p in session.query(TravelerIdentity).filter(scope.managed_people(session, user)).all():
        out.setdefault(p.display_name.casefold(), p)
    return out


# --------------------------------------------------------------------------- the preview's choices
# Their own single values: key -> what the page calls it.
VALUES = {"nationality": "Nationality", "base_currency": "Home currency", "timezone": "Time zone",
          "aliases": "Other names on bookings", "notes": "Notes about you", "homes": "Homes",
          "discovery": "Discovery preferences", "packing": "Packing preferences", "look": "Theme"}
_TRAVELLER = ("nationality", "base_currency", "timezone", "aliases", "notes")


def _mine(session: Session, user: User) -> dict:
    """The importer's own values, as the archive would write them."""
    from app import archive
    me = session.get(TravelerIdentity, user.traveler_id) if user.traveler_id else None
    if me is None:
        return {}
    row = archive._traveller(me)
    hidden = who.profile_hidden(me, user.id)         # someone else's words (D-289)
    return {**{k: row[k] or None for k in _TRAVELLER},
            "homes": len(archive._homes(session, me.id)),
            "discovery": None if hidden else bool(
                (archive._profile(session, DiscoveryProfile, me.id) or {}).get("values")),
            "packing": bool((archive._profile(session, PackingProfile, me.id) or {}).get("values")),
            "look": {"theme": user.ui_theme or "base",
                     "scenery": True if user.scenery is None else bool(user.scenery),
                     "theme_every": user.theme_every or "day", "theme_fallback": user.theme_fallback},
            "hidden": hidden}


def _theirs(plan: dict) -> dict:
    me = plan["me"] or {}
    out = {k: me.get(k) or None for k in _TRAVELLER}
    if out["nationality"] and not re.fullmatch(r"[A-Z]{2}", out["nationality"]):
        out["nationality"] = None
    if out["base_currency"] and not re.fullmatch(r"[A-Z]{3}", out["base_currency"]):
        out["base_currency"] = None
    out["timezone"] = valid_zone(out["timezone"])
    look = dict(plan["look"])
    if not themes.is_fallback(look["theme_fallback"]):
        look["theme_fallback"] = None
    return {**out, "homes": plan["homes"], "discovery": plan["discovery"],
            "packing": plan["packing"], "look": look if themes.is_choice(look["theme"]) else None}


def shown(key: str, value) -> str:
    """One of VALUES for the preview."""
    if key == "look":
        special = {"random": "Surprise me", "next-trip": "Match my next trip"}
        name = special.get(value["theme"]) or next(
            (t["name"] for t in themes.picker() if t["id"] == value["theme"]), value["theme"])
        return name + ("" if value["scenery"] else ", no scenery")
    if key == "homes":
        return f"{value} home" + ("" if value == 1 else "s")
    if key in ("discovery", "packing"):
        return "filled in"
    if key == "aliases":
        value = ", ".join(value)
    return value if len(value) <= 120 else value[:119] + "…"


def offer(session: Session, user: User, plan: dict, here: Here) -> dict:
    """What the preview shows and asks. The defaults keep what they have."""
    trips = []
    for t in plan["trips"]:
        local, gone = here.find("trip", t["id"])
        trips.append({**t, "local": local, "gone": gone and local is None})
    mine, theirs, values = _mine(session, user), _theirs(plan), []
    if mine:
        came = here.same or here.profile_came()
        for key, label in VALUES.items():
            if key == "discovery" and mine["hidden"]:
                continue
            a, b = mine[key], theirs[key]
            # Homes and preferences are lists: two that are filled in may differ,
            # so ask. Once it all came over, an empty one was emptied here.
            if not b or a == b and key in (*_TRAVELLER, "look"):
                continue
            empty = not a                # never the theme: a default looks like a choice
            values.append({"key": key, "label": label, "mine": a, "theirs": b, "has": not empty,
                           "use": empty and not came})
    known, people = candidates(session, user), []
    living = {p.id for p in _people_of(session, user)}
    for p in plan["people"]:
        same = known.get(p["name"].casefold())
        people.append({**p, "local": _living(here.person(p["name"]), living),
                       "known": same is not None, "same": here.same and same is not None})
    names = Counter(p["name"].casefold() for p in people)
    for p in people:                     # two Mums: a name doesn't say which this is
        if names[p["name"].casefold()] > 1:
            p["local"] = None
    kinds = {}
    for kind, ids in plan["ids"].items():
        found = [here.find(kind, i) for i in ids]
        kinds[kind] = {"all": len(ids), "here": sum(1 for local, _ in found if local),
                       "gone": sum(1 for local, gone in found if gone and not local)}
    keys = {k for (k,) in session.query(SavedPlace.place_key).filter(SavedPlace.owner_id == user.id)}
    kinds["place"]["here"] = sum(
        1 for i, k in zip(plan["ids"]["place"], plan["place_keys"])
        if k in keys or here.find("place", i)[0])
    return {"trips": trips, "values": values, "people": people, "kinds": kinds,
            "manager": scope.is_household_manager(session, user),
            "documents": documents_svc.status(session)[1],
            "room": documents_svc.quota_bytes(user) - documents_svc.used_bytes(session, user)}


def _living(local: str | None, living: set[int]) -> int | None:
    """An earlier import's person, while this person still looks after them."""
    return int(local) if local is not None and local.isdigit() and int(local) in living else None


def _people_of(session: Session, user: User) -> list[TravelerIdentity]:
    """Those without a login whom this person made or whose household they manage."""
    return session.query(TravelerIdentity).filter(
        (TravelerIdentity.owner_id == user.id) & TravelerIdentity.household_id.is_(None)
        | scope.managed_people(session, user), scope.no_account(),
        TravelerIdentity.kind != "self").all()


# --------------------------------------------------------------------------- the import
class Stopped(RuntimeError):
    """The account is gone, or on its way out (D-242)."""


@dataclass
class Choices:
    """What the person answered. Everything is checked against the plan again, so
    a made-up answer does nothing."""
    trips: set[int]                      # which of plan["trips"]
    same: set[str] = field(default_factory=set)          # persons who are one of theirs
    household: set[str] = field(default_factory=set)     # persons to bring into it
    values: set[str] = field(default_factory=set)        # their own values to replace
    again: bool = False                  # bring back what they deleted, besides trips

    def dump(self) -> dict:
        return {k: sorted(v) if isinstance(v, set) else v for k, v in vars(self).items()}

    @classmethod
    def load(cls, doc: dict) -> Choices:
        return cls(**{k: set(v) if isinstance(v, list) else v for k, v in doc.items()})


class Import:
    """One run. `session` is its own, and every step commits what it did, so the
    person sees it grow and a stop loses at most one trip. Running it again with
    the same answers carries on: `origins` says what is done."""

    def __init__(self, session: Session, user_id: str, reader: Reader, plan: dict,
                 choices: Choices, state: dict, step: Callable[[], None]):
        self.s, self.r, self.plan, self.choices = session, reader, plan, choices
        self.user_id, self.state, self._step = user_id, state, step
        self.user = self._begin()
        self.here = Here(session, self.user, plan["server_id"], plan["ids"])
        self.maps = Maps(self.here)
        # Local ids made by this import, before it stopped too if it did.
        self.new_trips = {t["id"] for t in state["trips"]}
        session.commit()

    # ------------------------------------------------------------------ bookkeeping
    def _begin(self) -> User:
        """Start a transaction holding the person's row: a trip file imported at
        the same moment waits its turn, and so does the deletion of the account."""
        user = self.s.get(User, self.user_id, with_for_update=True, populate_existing=True)
        if user is None or authn.deletion_pending(user) or not user.is_active:
            self.s.rollback()
            raise Stopped
        return user

    def _count(self, kind: str, what: str, n: int = 1) -> None:
        row = self.state["did"].setdefault(kind, {})
        row[what] = row.get(what, 0) + n

    def _commit(self) -> None:
        self.s.commit()
        self.s.expunge_all()             # or a large account would all stay in memory
        self._step()

    def _remember(self, kind: str, pairs: list[tuple[str, str]]) -> None:
        """The `origins` rows for what was just made. A row that says the same id
        is something of theirs that still exists is left alone: another file can
        carry the same ids."""
        for at in range(0, len(pairs), CHUNK):
            some = dict(pairs[at:at + CHUNK])
            known = {o.origin_id: o for o in self.s.query(Origin).filter(
                Origin.user_id == self.user_id, Origin.via == VIA, Origin.kind == kind,
                Origin.server_id == self.plan["server_id"], Origin.origin_id.in_(list(some)))}
            for origin, local in some.items():
                row = known.get(origin)
                if row is None:
                    self.s.add(Origin(user_id=self.user_id, via=VIA, kind=kind, origin_id=origin,
                                      server_id=self.plan["server_id"], local_id=local))
                elif not self.here.alive(kind, row.local_id):
                    row.local_id = local

    def _wanted(self, kind: str, origin: str) -> bool:
        """Is this one to be made? Counts the ones that aren't."""
        local, gone = self.here.find(kind, origin)
        if local is None and (not gone or self.choices.again):
            return True
        self._count(kind, "here" if local else "gone")
        return False

    def _add_all(self, kind: str, rows: list[tuple[str, list]]) -> None:
        """(archive id, [the row, and what hangs on it]), a chunk at a time."""
        for at in range(0, len(rows), CHUNK):
            some = rows[at:at + CHUNK]
            self._begin()
            for _, made in some:
                self.s.add_all(made)
            pairs = [(origin, made[0].id) for origin, made in some]
            self._remember(kind, pairs)
            self._commit()
            for origin, local in pairs:
                self.here.added(kind, origin, local)
            self._count(kind, "added", len(some))

    # ------------------------------------------------------------------ the order of it
    def run(self) -> None:
        self._people()
        self._packing()
        for n, trip in enumerate(self.plan["trips"]):
            self._trip(n, trip)
        self._places()
        self._journal()
        self._captures()
        self._documents()                # last: a scan can be slow, and may be off
        self._profile()
        self._begin()
        did = self.state["did"]
        self.s.add(AccountEvent(
            user_id=self.user_id, actor_id=self.user_id, action="archive_imported",
            detail=", ".join(f"{did.get(k, {}).get('added', 0)} {label}" for k, label in (
                ("trip", "trips"), ("journal", "journal entries"), ("place", "places"),
                ("document", "files")))))
        self._commit()

    # ------------------------------------------------------------------ people
    def _people(self) -> None:
        """Everyone the chosen trips name, and everyone in people.json. A name and
        no more unless the file has more (D-100, D-265)."""
        doc = {p["person"]: p for p in self.r.json("people.json", "people")["people"]} \
            if "people.json" in self.r.files else {}
        user = self._begin()
        done = self.state["people"]      # person -> traveller: a stopped run's work
        living = {p.id for p in _people_of(self.s, user)}
        known = candidates(self.s, user)
        taken = {n for (n,) in self.s.query(TravelerIdentity.display_name)
                 .filter(TravelerIdentity.owner_id == user.id)}
        names = Counter(p["name"].casefold() for p in self.plan["people"])
        household, marked = [], set()
        for p in self.plan["people"]:
            if done.get(p["person"]) in living:
                continue
            once = names[p["name"].casefold()] == 1
            # Two of a name can't be told apart later, so `origins` only knows that
            # they came: a trip that needs one of them asks again.
            key = p["name"] if once else p["name"] + _MANY
            before = self.here.person(key)
            back = _living(before, living) if once else None
            needed = any(n in self.choices.trips for n in p["trips"])
            if back is not None:
                done[p["person"]] = back
                self._count("person", "here")
                continue
            if not needed and (not p["full"] or before is not None and not (
                    self.choices.again and _living(before, living) is None)):
                continue
            # Each of theirs once: two Mums stay two people.
            row = known.pop(p["name"].casefold(), None) if p["person"] in self.choices.same else None
            if row is not None:
                self._count("person", "matched")
                if p["full"] and not self.here.same:
                    self._fill(user, row, doc[p["person"]])
            else:
                row = make(TravelerIdentity, display_name=_free_name(p["name"], taken), kind="guest",
                           generic=not p["full"], owner_id=user.id)
                taken.add(row.display_name)
                self.s.add(row)
                self.s.flush()
                self._count("person", "added")
                if p["full"]:
                    self._fill(user, row, doc[p["person"]], new=True)
                    if p["person"] in self.choices.household:
                        household.append(row.id)
            done[p["person"]] = row.id
            if once or key not in marked:
                marked.add(key)
                self._remember("person", [(_person_id(key), str(row.id))])
                self.s.flush()
        self._commit()
        self._to_household(household)

    def _to_household(self, ids: list[int]) -> None:
        """The household's own rules decide: a manager, room for one more, and no
        two of a name (SPEC-16 §6)."""
        from app import households
        for tid in ids:
            user = self._begin()
            try:
                households.bring_in(self.s, user, tid)
                self._count("person", "household")
            except households.Refused as why:
                self.s.rollback()
                self.state["notes"].append(f"Not added to your household: {why}")
        self._commit()

    def _fill(self, user: User, row: TravelerIdentity, doc: dict, *, new: bool = False) -> None:
        """A person's homes, details and preferences, where they have none. Someone
        in a household only as its manager (SPEC-16 §4); anyone else is one the
        importer made, and nobody is linked to them."""
        from app import acting
        if not new and row.household_id is not None:
            row = acting.hold(self.s, user, row.id)
        elif not new:
            row = self.s.query(TravelerIdentity).filter(
                TravelerIdentity.id == row.id, TravelerIdentity.owner_id == user.id,
                TravelerIdentity.household_id.is_(None), scope.no_account(),
            ).with_for_update().populate_existing().first()
        if not new:
            if row is None:
                return
        links = Links()
        try:
            values = traveller_values(doc)
            homes = home_rows(doc["homes"], row.id)
            profiles = [(model, profile_row(model, doc[key], row.id, links))
                        for key, model in (("discovery", DiscoveryProfile),
                                           ("packing", PackingProfile)) if doc[key]]
        except Unfit:
            self._count("person", "unfit")
            return
        for key, value in values.items():
            if value and not getattr(row, key):
                setattr(row, key, value)
        if not self.s.query(HomeProfile.id).filter(HomeProfile.traveler_id == row.id).first():
            self.s.add_all(homes)
        for model, profile in profiles:
            if self.s.query(model.id).filter(model.traveler_id == row.id).first():
                continue
            if model is DiscoveryProfile:
                if row.profile_user_id is not None:
                    continue                             # another account's (D-289)
                self.s.add(profile)
                who.profile_saved(self.s, row.id, None)
            else:
                self.s.add(profile)
        self.s.flush()

    # ------------------------------------------------------------------ packing
    def _packing(self) -> None:
        doc, links = self.r.json("profile/packing.json", "packing"), Links()

        def each(kind: str, rows: list[dict], build) -> None:
            made = []
            for row in rows:
                if not self._wanted(kind, row["id"]):
                    continue
                try:
                    made.append((row["id"], build(row)))
                except Unfit:
                    self._count(kind, "unfit")
            self._add_all(kind, made)

        def plain(row: dict, *keys: str) -> dict:
            return {**{k: row[k] for k in keys}, "id": new_id(), "user_id": self.user_id,
                    "created_at": when(row["created_at"]), "updated_at": when(row["updated_at"])}
        each("bag", doc["bags"], lambda b: [make(
            Bag, **plain(b, "label", "kind", "capacity", "enabled"))])
        each("inventory", doc["inventory"], lambda i: [make(
            InventoryItem, **plain(i, "type_key", "label", "category", "tags", "quantity",
                                   "must_have", "volume_l", "brand", "notes", "enabled", "kind",
                                   "reorder_threshold"),
            usage_rate=links.loose(i["usage_rate"], dict), reorder_url=links.url(i["reorder_url"]))])

        def template(t: dict) -> list:
            row = make(PackingTemplate, **plain(t, "type_key", "name", "keyword"))
            lines = [(self.maps.get("inventory", x["inventory_item_id"]), x["quantity"])
                     for x in t["items"]]
            return [row, *(make(PackingTemplateItem, id=new_id(), template_id=row.id,
                                inventory_item_id=item, quantity=n) for item, n in lines if item)]
        each("template", doc["templates"], template)

    # ------------------------------------------------------------------ trips
    def _trip(self, n: int, head: dict) -> None:
        local, gone = self.here.find("trip", head["id"])
        if local is not None:
            self._count("trip", "here")
            return
        if n not in self.choices.trips or head["problem"]:
            self._count("trip", "unfit" if head["problem"] else "gone" if gone else "left")
            return
        doc = self.r.json(head["path"], "trip")
        people = self.state["people"]
        try:
            user = self._begin()
            me = next((p["ref"] for p in doc["travellers"] if p["is_me"]), None)
            refs = {p["ref"]: user.traveler_id if p["is_me"] else people[p["person"]]
                    for p in doc["travellers"]}
            made = trip_rows(doc, user, refs, me, self.maps.get)
            self._write_trip(user, doc, made, refs, me)
        except Stopped:
            raise
        except _Already:
            self.s.rollback()
            self.s.expunge_all()
            self._count("trip", "here")
            return
        except Exception as ex:
            # This one trip stays out and can be tried again. Only what kind of
            # error is kept: a database's own words quote the values (§7.7).
            self.s.rollback()
            self.s.expunge_all()
            self._count("trip", "failed")
            self.state["failed"].append({"n": n, "name": head["name"], "why": type(ex).__name__})
            self._step()
            return
        self.here.added("trip", doc["id"], made.trip.id)
        for origin, act in made.activities:
            self.here.added("activity", origin, act.id)
        self.new_trips.add(made.trip.id)
        self._count("trip", "added")
        for key, count in made.here.items():
            self._count("in_trips", key, count)
        for currency, total in made.totals.items():
            totals = self.state["totals"]
            totals[currency] = str(Decimal(totals.get(currency, "0")) + Decimal(total))
        self.state["trips"].append({"id": made.trip.id, "name": head["name"]})
        self._commit()

    def _write_trip(self, user: User, doc: dict, made: TripRows, refs: dict[str, int],
                    me: str | None) -> None:
        self.s.add(made.trip)
        self.s.flush()
        # From that flush on nobody else writes. A trip file imported since the
        # first look shows now.
        ids = {doc["id"]} if self.plan["server_id"] else set()
        if ids and self.s.query(Origin.local_id).join(Trip, Trip.id == Origin.local_id).filter(
                Origin.user_id == user.id, Origin.via == VIA, Origin.kind == "trip",
                Origin.server_id == self.plan["server_id"], Origin.origin_id.in_(ids),
                Trip.owner_id == user.id).first() is not None:
            raise _Already
        for p in doc["travellers"]:
            if p["on_trip"] is not False:
                # No `by`: importing is nobody's yes to sharing preferences (D-289).
                who.add_to_roster(self.s, made.trip.id, self.s.get(TravelerIdentity, refs[p["ref"]]))
        if made.here.pop("said_no", 0):
            # Their own no comes along. It only ever keeps something private.
            row = self.s.get(TripTraveler, {"trip_id": made.trip.id, "traveler_id": refs[me]})
            if row is not None:
                at = doc["my_preferences"]["answered_at"]
                row.prefs_no_at = when(at) or datetime.now(timezone.utc)
        self.s.add_all([a for _, a in made.activities])
        self.s.flush()
        for act in made.no_proposal:
            # A date-only hotel is given proposed times when it is made (D-252).
            # This one was made long ago, and they had cleared them.
            if act.proposed_start:
                proposals.clear_proposal(act)
                flag_modified(act, "updated_at")         # it wasn't changed now
        self.s.add_all(made.rows)
        self.s.flush()                   # so what fails after this is about `origins`
        self._remember("trip", [(doc["id"], made.trip.id)])
        self._remember("activity", [(origin, act.id) for origin, act in made.activities])
        try:
            self.s.commit()
        except IntegrityError:
            raise _Already from None     # the unique index on origins: it came meanwhile

    def _trip_of(self, origin: str | None) -> str | None:
        return self.maps.get("trip", origin)

    # ------------------------------------------------------------------ places and lists
    def _places(self) -> None:
        doc, links, rows = self.r.json("places.json", "places"), Links(), []
        self._begin()
        keys = {k: i for k, i in self.s.query(SavedPlace.place_key, SavedPlace.id)
                .filter(SavedPlace.owner_id == self.user_id)}
        self.s.commit()
        filings: list[tuple[str, dict]] = []             # (place here, filing)
        same: list[tuple[str, str]] = []
        for p in doc["places"]:
            filed = p["filed_to"]
            local = self.maps.get("place", p["id"])
            if local is None and p["place_key"] in keys:
                # The same place, saved here too: theirs stays as it is.
                local = keys[p["place_key"]]
                self._count("place", "here")
                same.append((p["id"], local))
                self.here.added("place", p["id"], local)
            elif not self._wanted("place", p["id"]):
                pass
            else:
                try:
                    row = self._place(p, links)
                except Unfit:
                    self._count("place", "unfit")
                    continue
                keys[row.place_key], local = row.id, row.id
                rows.append((p["id"], [row]))
            if local is not None:
                filings += [(local, f) for f in filed]
        self._begin()
        self._remember("place", same)
        self._commit()
        self._add_all("place", rows)
        self._filings(filings)
        lists = []
        for lst in doc["lists"]:
            if not self._wanted("list", lst["id"]):
                continue
            try:
                row = make(PlaceList, id=new_id(), owner_id=self.user_id, name=lst["name"],
                           emoji=lst["emoji"], description=lst["description"],
                           position=lst["position"], source=lst["source"],
                           created_at=when(lst["created_at"]), updated_at=when(lst["updated_at"]))
                members = {self.maps.get("place", m["place_id"]): m for m in lst["places"]}
                members.pop(None, None)
                lists.append((lst["id"], [row, *(make(
                    PlaceListMember, id=new_id(), owner_id=self.user_id, list_id=row.id, place_id=pid,
                    position=m["position"], added_at=when(m["added_at"]))
                    for pid, m in members.items())]))
            except Unfit:
                self._count("list", "unfit")
        self._add_all("list", lists)

    def _place(self, p: dict, links: Links) -> SavedPlace:
        if not p["place_key"] or not p["name"].strip():
            raise Unfit("It isn't in the form Run·dere uses")
        lat, lon = coordinates(p["lat"], p["lon"])
        plain = {k: p[k] for k in ("place_key", "name", "address", "category", "notes", "source",
                                   "todo", "locality", "region", "country_code", "locality_source")}
        row = make(SavedPlace, id=new_id(), owner_id=self.user_id, lat=lat, lon=lon,
                   name_key=places_svc.name_key(p["name"])[:200],
                   status=(places_svc.DISMISSED if p["dismissed"] else one_of(
                       p["status"], (places_svc.SAVED, places_svc.FILED), places_svc.SAVED)),
                   activity_type=one_of(p["activity_type"], TRIP_ACTIVITY_TYPES, "tour"),
                   provider=one_of(p["provider"], places_svc._PROVIDERS, "other"),
                   source_url=links.url(p["source_url"]), visited_on=a_day(p["visited_on"]),
                   priority=one_of(p["priority"], places_svc.PRIORITIES, places_svc.SOMEDAY),
                   created_at=when(p["created_at"]), updated_at=when(p["updated_at"]), **plain)
        places_svc.refresh(row)          # its search text; with no geocoder, nothing leaves
        return row

    def _filings(self, filings: list[tuple[str, dict]]) -> None:
        """Which trips a place was put on. For a place they had already, only on
        the trips this import made."""
        for at in range(0, len(filings), CHUNK):
            self._begin()
            some = filings[at:at + CHUNK]
            there = set(self.s.query(SavedPlaceFiling.place_id, SavedPlaceFiling.trip_id).filter(
                SavedPlaceFiling.place_id.in_([p for p, _ in some])).all())
            for place, f in some:
                trip = self._trip_of(f["trip_id"])
                if trip not in self.new_trips or (place, trip) in there:
                    continue
                there.add((place, trip))
                self.s.add(make(SavedPlaceFiling, id=new_id(), owner_id=self.user_id, place_id=place,
                                trip_id=trip, activity_id=self.maps.get("activity", f["activity_id"]),
                                created_at=when(f["filed_at"])))
            self._commit()

    # ------------------------------------------------------------------ journal
    def _attach(self, model, kind: str, rows: list[dict]) -> None:
        """What came over earlier without its trip, now that this run made the
        trip. Only an empty link is filled in."""
        late = [(local, trip) for r in rows if r["trip_id"]
                and (trip := self._trip_of(r["trip_id"])) in self.new_trips
                and (local := self.maps.get(kind, r["id"]))]
        for at in range(0, len(late), CHUNK):
            self._begin()
            for local, trip in late[at:at + CHUNK]:
                row = self.s.get(model, local)
                if row is not None and row.owner_id == self.user_id and row.trip_id is None:
                    row.trip_id = trip
            self._commit()

    def _journal(self) -> None:
        entries, links = self.r.json("journal.json", "journal")["entries"], Links()
        self._attach(JournalEntry, "journal", entries)
        rows, ids = [], {}
        for e in entries:
            if not self._wanted("journal", e["id"]):
                continue
            try:
                entry_date = a_day(e["entry_date"])
                if entry_date is None:
                    raise Unfit("It has a date Run·dere can't use")
                row = make(JournalEntry, id=new_id(), owner_id=self.user_id, entry_date=entry_date,
                           captured_at=when(e["captured_at"]), captured_tz=valid_zone(e["captured_tz"]),
                           trip_id=self._trip_of(e["trip_id"]), body=e["body"],
                           values=links.loose(e["values"], dict), source=e["source"],
                           created_at=when(e["created_at"]), updated_at=when(e["updated_at"]),
                           **place_columns(e["place"]))
            except Unfit:
                self._count("journal", "unfit")
                continue
            if e["trip_id"] and row.trip_id is None:
                self._count("journal", "loose")
            ids[e["id"]] = row
            rows.append((e["id"], [row]))
        for e in entries:
            if e["id"] in ids and e["duplicated_from"]:
                twin = ids.get(e["duplicated_from"])
                ids[e["id"]].duplicated_from = (
                    twin.id if twin else self.maps.get("journal", e["duplicated_from"]))
        self._add_all("journal", rows)

    # ------------------------------------------------------------------ captures
    def _captures(self) -> None:
        """Back in review, and nowhere near a write: not pending, which the next
        run of the resolver would send to a geocoder and to AdventureLog, and not
        approved. Approving or saving one here checks it first."""
        if "captures.json" not in self.r.files:
            return
        doc, links = self.r.json("captures.json", "captures")["captures"], Links()
        self._attach(TravelItem, "capture", doc)
        rows, groups = [], {}
        now = datetime.now(timezone.utc).isoformat()
        for c in doc:
            if not self._wanted("capture", c["id"]):
                continue
            payload = links.loose(c["payload"], dict)
            if bad_payload(payload):
                self._count("capture", "unfit")
                continue
            group = c["group"] and groups.setdefault(c["group"], new_id())
            given = {k: day(v) for k, v in c["given"].items() if v and day(v)}
            confidence = c["confidence"]
            try:
                row = make(
                    TravelItem, id=new_id(), owner_id=self.user_id, item_type=payload["item_type"],
                    schema_version="1.5.0", booking_group_id=group,
                    segment_index=c["segment_index"], segment_count=c["segment_count"],
                    trip_id=self._trip_of(c["trip_id"]),
                    source={"type": c["source"]["type"], "ref": "archive", "thread_ref": None,
                            "received_at": iso(c["source"]["received_at"]) or now,
                            "document_timestamp": iso(c["source"]["document_timestamp"]),
                            "api_key_id": None, "capture_context": given or None},
                    extraction={"extractor": one_of(c["extractor"], EXTRACTORS, "manual"),
                                "model": None, "prompt_version": None, "ran_at": now,
                                "confidence": confidence if confidence is not None
                                and 0 <= confidence <= 1 else 0.5, "payload": payload},
                    status={"extract": "ok", "resolve": "needs_review", "airtrail": "pending",
                            "adventurelog": {}},
                    revision={"field_locks": [f for f in c["locked_fields"][:200]
                                              if f.startswith("/") and len(f) <= 200]},
                    review={"required": True, "reasons": ["from_archive", *(
                        r for r in _ABOUT_THE_TEXT if r in c["reasons"])]},
                    created_at=when(c["created_at"]), updated_at=when(c["updated_at"]))
            except Unfit:
                self._count("capture", "unfit")
                continue
            rows.append((c["id"], [row]))
        self._add_all("capture", rows)

    # ------------------------------------------------------------------ documents
    def _documents(self) -> None:
        """Each file as if it were uploaded now: its type, the virus scan, their
        room (D-196). It goes into their own folder, looked for among their own
        files only, so nobody learns that someone else has the same one."""
        doc = self.r.json("documents/index.json", "documents")["documents"]
        self._attach(Document, "document", doc)
        self._begin()
        off = documents_svc.status(self.s)[1]
        self.s.commit()
        for d in doc:
            if d["path"] is None:                        # deleted there too, or missing
                if self.maps.get("document", d["id"]) is None:
                    self._count("document", "removed")
                continue
            if not self._wanted("document", d["id"]):
                continue
            if off:
                self._count("document", "skipped")
                continue
            if self.r.files[d["path"]]["bytes"] > documents_svc.settings.document_max_mb * MB:
                self._count("document", "refused")
                continue
            data = b"".join(self.r.chunks(d["path"]))
            # The name goes into the scanner's request as well as our own headers.
            name = "".join(ch for ch in d["filename"] or "" if ch.isprintable() and ch not in '"\\')
            # Not holding their row: a scan can take a minute.
            user = self.s.get(User, self.user_id, populate_existing=True)
            if user is None or authn.deletion_pending(user):
                self.s.rollback()
                raise Stopped
            try:
                row, created = documents_svc.save(self.s, user, data, name, source="import",
                                                  trip_id=self._trip_of(d["trip_id"]))
                if created:
                    # When they got it, which its keeping time counts from.
                    try:
                        row.created_at = when(d["uploaded_at"]) or row.created_at
                    except Unfit:
                        pass
                self._remember("document", [(d["id"], row.id)])
                local = row.id
                self._commit()
                self.here.added("document", d["id"], local)
                self._count("document", "added" if created else "here")
            except documents_svc.Refused:
                self.s.rollback()
                self._count("document", "refused")
            except documents_svc.Unavailable:            # no scanner, no files
                self.s.rollback()
                off = "stopped"
                self._count("document", "skipped")

    # ------------------------------------------------------------------ their own values
    def _profile(self) -> None:
        """The values they chose to take from the archive, and no other."""
        user = self._begin()
        mine = _mine(self.s, user)
        if not mine:
            self.s.commit()
            return
        me = self.s.get(TravelerIdentity, user.traveler_id)
        theirs, links = _theirs(self.plan), Links()
        want = {k for k in self.choices.values if k in VALUES and theirs[k]}
        doc = self.r.json("profile/traveller.json", "traveller")
        try:
            values = traveller_values(doc["traveller"]) if doc["traveller"] else {}
            for key in want & set(_TRAVELLER):
                setattr(me, key, values[key])
            if "homes" in want:
                rows = home_rows(doc["homes"], me.id)
                self.s.query(HomeProfile).filter(HomeProfile.traveler_id == me.id).delete(
                    synchronize_session=False)
                self.s.add_all(rows)
            for key, model in (("discovery", DiscoveryProfile), ("packing", PackingProfile)):
                if key not in want or key == "discovery" and mine["hidden"]:
                    continue
                source = (self.r.json("profile/discovery.json", "discovery") if key == "discovery"
                          else self.r.json("profile/packing.json", "packing"))["profile"]
                row = profile_row(model, source, me.id, links)
                self.s.query(model).filter(model.traveler_id == me.id).delete(
                    synchronize_session=False)
                self.s.add(row)
                if key == "discovery":
                    who.profile_saved(self.s, me.id, user.id)
        except Unfit:
            self.s.rollback()
            self.state["notes"].append("Your own details in the archive weren't in the form Run·dere "
                                       "uses, so yours stay as they are.")
            user, want = self._begin(), set()
        if "look" in want:
            look = theirs["look"]
            user.ui_theme, user.scenery = look["theme"], look["scenery"]
            user.theme_every, user.theme_fallback = look["theme_every"], look["theme_fallback"]
        self.state["values"] = [VALUES[k] for k in VALUES if k in want]
        self._remember(ME, [(ME, str(user.traveler_id))])
        self._commit()


# Why a capture waited there that is still so here. The other reasons were about
# that server's trips, or AirTrail and AdventureLog.
_ABOUT_THE_TEXT = ("low_confidence", "missing_time", "missing_timezone", "missing_passenger_list",
                   "missing_travel_date", "missing_capture_context", "route_unparsed",
                   "unknown_type", "segment_count_mismatch", "ai_off")


class _Already(Exception):
    """The trip came some other way while this ran."""
