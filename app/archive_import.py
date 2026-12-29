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
file's own (D-276), so a trip that came as a file isn't doubled by an archive. An
archive also says where its rows were before that, so what moved away and comes back
is known too. Those are claims like any other: they are looked up among this
person's own rows and nowhere else (D-295).
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

from sqlalchemy.exc import IntegrityError, InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app import archive_shapes as shapes
from app import authn, scope, server_identity, themes
from app import documents as documents_svc
from app import places as places_svc
from app.archive_read import MB, BadArchive, Reader
from app.archive_rows import (EXTRACTORS, UUID, Links, TripRows, Unfit, a_day, bad_payload, claims,
                              coordinates, home_rows, iso, journal_text, make, new_id, one_of, place_columns,
                              profile_row, traveller_values, trip_rows, when,
                              within)
from app.clock import valid_zone
from app.models import (AccountEvent, Bag, DiscoveryProfile, Document, HomeProfile, InventoryItem,
                        JournalEntry, Origin, PackingProfile, PackingTemplate, PackingTemplateItem,
                        PlaceList, PlaceListMember, SavedPlace, SavedPlaceFiling, TravelerIdentity,
                        TravelItem, Trip, TripActivity, TripTraveler, User)
from app.trip_file import VIA, _free_name, own_people
from app.trip_outgoing import day
from app.trips import proposals, who
from app.trips.types import TRIP_ACTIVITY_TYPES

log = logging.getLogger("rundere.import")

SECOND = " (second copy)"                # on the name of a trip they asked to have twice
CHUNK = 500                              # rows in one transaction, outside a trip
KEEP_DAYS = 30                           # every file in an archive is here for at least this long
NAMED = 50                               # how many of the files that go soon are named


def outage(ex: Exception) -> bool:
    """Is it the server that failed, and not one row? A full disk or a database that
    is away stops the import, and Carry on does the rest. Anything else costs the row
    it was about, or Carry on would stop there each time."""
    if isinstance(ex, OperationalError):
        # Postgres' class 54 is a row past one of its limits. It would fail again.
        return not str(getattr(ex.orig, "sqlstate", None) or "").startswith("54")
    return isinstance(ex, (OSError, MemoryError, BadArchive, InterfaceError, PoolTimeout))


# --------------------------------------------------------------------------- what is here already
# kind -> (model, whose it is). `person` and `activity` are looked up apart.
_KINDS = {"trip": (Trip, Trip.owner_id), "place": (SavedPlace, SavedPlace.owner_id),
          "list": (PlaceList, PlaceList.owner_id), "journal": (JournalEntry, JournalEntry.owner_id),
          "document": (Document, Document.owner_id), "capture": (TravelItem, TravelItem.owner_id),
          "inventory": (InventoryItem, InventoryItem.user_id),
          "template": (PackingTemplate, PackingTemplate.user_id), "bag": (Bag, Bag.user_id)}
ME = "me"                                # origins.kind of "their own profile came over once"


def _person_id(name: str, nth: int = 0) -> str:
    """People have no id outside their server, so a name stands in for one. Of two
    with one name each has a number, which says that they came and not who is who."""
    digest = hashlib.sha256(name.casefold().encode("utf-8")).hexdigest()
    return f"{_MANY}{nth}-{digest[:50]}" if nth else digest


_MANY = "many-"
_COPY = "-copy"                          # origins.kind of a second copy: trip-copy, journal-copy


def _moment(text: str) -> datetime:
    """A trip's `created_at`. One that can't be read says nothing."""
    try:
        at = when(text)
    except Unfit:
        at = None
    at = at or datetime.max
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


class Here:
    """What of an archive this person already has. Every answer is about rows of
    their own: an id that belongs to someone else here gets the same answer as
    one that belongs to nobody."""

    def __init__(self, session: Session, user: User, plan: dict):
        self.server_id, self._claims = plan["server_id"], plan["origins"]
        self._me = plan["me_origins"]
        self._server = server_identity.server_id()
        self._was: dict[tuple[str, str], list[tuple[str, str]]] = {}
        for kind, origin, server, local in session.query(
                Origin.kind, Origin.origin_id, Origin.server_id, Origin.local_id).filter(
                Origin.user_id == user.id, Origin.via == VIA):       # never a link's own
            self._was.setdefault((kind, origin), []).append((server, local))
        self._alive = {kind: {i for (i,) in session.query(model.id).filter(owner == user.id)}
                       for kind, (model, owner) in _KINDS.items()}
        # A trip on another server that they joined is somebody else's (SPEC-14 §6.2).
        self._alive["trip"] = {i for (i,) in session.query(Trip.id).filter(
            Trip.owner_id == user.id, scope.not_linked())}
        # A file the retention job removed is a name without a file (D-196).
        self._alive["document"] = {i for (i,) in session.query(Document.id).filter(
            Document.owner_id == user.id, Document.purged_at.is_(None))}
        self._alive["activity"] = {i for (i,) in session.query(TripActivity.id).join(
            Trip, Trip.id == TripActivity.trip_id).filter(
            Trip.owner_id == user.id, scope.not_linked())}
        # An archive from before 5.3 doesn't say which server it is from, but its
        # ids do: one of theirs in it, and it was this one.
        said = [(kind, self.server_id, i) for kind, rows in plan["ids"].items() for i in rows]
        said += [("trip", self.server_id, t["id"]) for t in plan["trips"]]
        said += [(kind, server, i) for kind, rows in self._claims.items()
                 for pairs in rows.values() for server, i in pairs]
        self._blank = any(not server and UUID.fullmatch(i) and i in self._alive.get(kind, ())
                          for kind, server, i in said)
        # The same for an earlier import, when only one of the two archives says.
        self._older = any(server == self.server_id and UUID.fullmatch(i) and any(
            s != server and "" in (s, server) for s, _ in self._was.get((kind, i), ()))
            for kind, server, i in said)
        # Someone who deleted their account here and starts again in a new one: it is
        # younger than every trip said to be from here, so it never had any of them.
        self._young = False
        made = [t["created"] for t in plan["trips"]
                if any(self.home(s) for s, _ in ((self.server_id, ""), *self.claims("trip", t["id"])))]
        if made and user.created_at is not None:
            since = user.created_at
            since = since if since.tzinfo else since.replace(tzinfo=timezone.utc)
            self._young = all(on and since > _moment(on) for on in made)
        # Their own server's archive: what isn't here any more, they deleted.
        self.same = self.home(self.server_id)

    def home(self, server: str) -> bool:
        """Does this name the server we are on, and an account that was there?"""
        return not self._young and (server == self._server or not server and self._blank)

    def claims(self, kind: str, origin: str) -> list[list[str]]:
        return self._claims.get(kind, {}).get(origin, [])

    def _one(self, kind: str, server_id: str, origin: str) -> tuple[str | None, bool]:
        random = UUID.fullmatch(origin) is not None
        was = [local for server, local in self._was.get((kind, origin), [])
               # An archive from before 5.3 has no server id. A uuid is enough.
               if server == server_id or random and "" in (server, server_id)]
        alive = self._alive.get(kind, set())
        for local in was:
            if local in alive:
                return local, False
        if random and origin in alive:
            return origin, False
        return None, bool(was) or self.home(server_id)

    def find(self, kind: str, origin: str) -> tuple[str | None, bool]:
        """(their row for it, whether they had one that is gone). By its id on the
        server the archive is from, or by one it says it had before that."""
        gone = False
        for server, known_as in ((self.server_id, origin), *self.claims(kind, origin)):
            local, was = self._one(kind, server, known_as)
            if local is not None:
                return local, False
            gone = gone or was
        return None, gone

    def persons(self, server_id: str, origin: str) -> list[str]:
        """The travellers an earlier import made for a name."""
        return [local for server, local in self._was.get(("person", origin), [])
                if server == server_id or self._older and "" in (server, server_id)]

    def profile_came(self) -> bool:
        return (any(server == self.server_id for server, _ in self._was.get((ME, ME), []))
                or any(self.home(server) for server, _ in self._me))

    def copy(self, kind: str, origin: str) -> str | None:
        """The second copy they asked for earlier, while they have it."""
        return next((local for server, local in self._was.get((kind + _COPY, origin), [])
                     if server == self.server_id and self.alive(kind, local)), None)

    def added(self, kind: str, origin: str, local: str) -> None:
        self._was.setdefault((kind, origin), []).insert(0, (self.server_id, local))
        self._alive.setdefault(kind.removesuffix(_COPY), set()).add(local)

    def alive(self, kind: str, local: str) -> bool:
        return local in self._alive.get(kind.removesuffix(_COPY), set())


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


@dataclass
class Match:
    """Someone in the archive, next to the people this person has."""
    id: str                              # what `origins` calls them
    local: TravelerIdentity | None = None    # an earlier import made or matched them
    row: TravelerIdentity | None = None  # who they may be, for the person to say
    sure: bool = False                   # so likely that the box starts ticked
    came: bool = False                   # they are here, or were
    gone: bool = False                   # they were
    ours: bool = False                   # `row` is where the archive's one came from
    namesake: bool = False               # someone else of theirs has this name


def match_people(session: Session, user: User, plan: dict, here: Here) -> list[Match]:
    """One for each of plan["people"], and each of theirs for one at most. Someone
    with a login is never among them (D-199)."""
    living = {p.id: p for p in sorted(_people_of(session, user), key=lambda p: p.id)}
    names: dict[str, list[TravelerIdentity]] = {}
    for person in living.values():
        names.setdefault(person.display_name.casefold(), []).append(person)
    mine: dict[str, TravelerIdentity] = {}
    for name, rows in names.items():
        mine[_person_id(name)] = rows[0]
        if len(rows) > 1:
            mine |= {_person_id(name, n): row for n, row in enumerate(rows, start=1)}
    often = Counter(p["name"].casefold() for p in plan["people"])
    nth: Counter = Counter()
    used: set[int] = set()
    out = []
    for p in plan["people"]:
        name = p["name"].casefold()
        nth[name] += 1
        m = Match(_person_id(name, nth[name] if often[name] > 1 else 0))
        for server, origin in ((plan["server_id"], m.id), *p["origins"]):
            one = not origin.startswith(_MANY)
            before = here.persons(server, origin)
            m.came = m.came or bool(before) or here.home(server)
            for local in before:
                person = living.get(int(local)) if local.isdigit() else None
                if person is None or person.id in used:
                    continue
                if one:
                    m.local = m.local or person
                else:
                    m.row = m.row or person
            person = mine.get(origin) if here.home(server) else None
            if person is not None and person.id not in used and m.row is None:
                m.row, m.ours = person, True
                m.sure = one and len(names[person.display_name.casefold()]) == 1
        if m.local is not None:
            m.row, m.sure = None, False
        used |= {p.id for p in (m.local, m.row) if p is not None}
        out.append(m)
    known = candidates(session, user)
    for p, m in zip(plan["people"], out):
        person = known.get(p["name"].casefold())
        if m.local is None and m.row is None and person is not None and person.id not in used:
            m.row = person
            used.add(person.id)
        m.namesake = m.local is None and m.row is None and p["name"].casefold() in names
        m.gone = m.came and m.local is None and m.row is None
    return out


def rewritten(session: Session, plan: dict, here: Here) -> set[str]:
    """The archive's journal entries that are here and say something else, except
    those whose second copy they have (D-295)."""
    theirs = {}
    for origin, text in zip(plan["ids"]["journal"], plan["journal_text"]):
        local = here.find("journal", origin)[0]
        if local is not None and here.copy("journal", origin) is None:
            theirs[origin] = (local, text)
    ids, texts = list({local for local, _ in theirs.values()}), {}
    for at in range(0, len(ids), CHUNK):
        for i, on, body, values in session.query(
                JournalEntry.id, JournalEntry.entry_date, JournalEntry.body, JournalEntry.values
                ).filter(JournalEntry.id.in_(ids[at:at + CHUNK])):
            texts[i] = journal_text({"entry_date": on, "body": body or "", "values": values or {}})
    return {origin for origin, (local, text) in theirs.items() if texts.get(local) != text}


# --------------------------------------------------------------------------- the preview's choices
# Their own single values: key -> what the page calls it.
VALUES = {"nationality": "Nationality", "base_currency": "Home currency", "timezone": "Time zone",
          "aliases": "Other names on bookings", "notes": "Notes about you", "homes": "Homes",
          "discovery": "Discovery preferences", "packing": "Packing preferences", "look": "Theme"}
_TRAVELLER = ("nationality", "base_currency", "timezone", "aliases", "notes")
# Each of them -> the part of a traveller that is one account's own (D-294).
_PART = {**dict.fromkeys(_TRAVELLER, "details"), "homes": "homes", "discovery": "preferences",
         "packing": "packing"}


def _mine(session: Session, user: User) -> dict:
    """The importer's own values, as the archive would write them."""
    from app import archive
    me = session.get(TravelerIdentity, user.traveler_id) if user.traveler_id else None
    if me is None:
        return {}
    row = archive._traveller(me, user.id)

    def saved(model, part: str) -> dict:
        return (archive._profile(session, model, archive._shown(me, user.id, part)) or {}).get("values") or {}
    full = {**{k: row[k] or None for k in _TRAVELLER},
            "homes": archive._homes(session, archive._shown(me, user.id, "homes")),
            "discovery": saved(DiscoveryProfile, "preferences"),
            "packing": saved(PackingProfile, "packing"),
            "look": {"theme": user.ui_theme or "base",
                     "scenery": True if user.scenery is None else bool(user.scenery),
                     "theme_every": user.theme_every or "day", "theme_fallback": user.theme_fallback}}
    # Another account's words: blank above, and why (D-294).
    notice = {k: who.notice(me, user.id, part) for k, part in _PART.items()}
    return {**full, "homes": len(full["homes"]), "discovery": bool(full["discovery"]),
            "packing": bool(full["packing"]), "notice": notice,
            # What `seen` is made of: all of it, but of another account's only whose it is.
            "whole": {k: ["kept", getattr(me, who.PARTS[_PART[k]])] if notice.get(k) else ["mine", v]
                      for k, v in full.items()}}


def seen(token: str, key: str, whole) -> str:
    """A digest of what someone has here for one of VALUES. The preview's form carries
    it, so that the import replaces only what was on the page they answered."""
    said = json.dumps([token, key, whole], sort_keys=True, default=str)
    return hashlib.sha256(said.encode()).hexdigest()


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


def _settle(session: Session, row: Document, before: date | None = None) -> None:
    """How long a file of the archive stays, decided once its trip is known: what the
    rule says, never sooner than the day it had `before` it got its trip, and at least
    KEEP_DAYS from now unless an import gave it that already. So someone who sees their
    files here and deletes the old account can still download one that is due
    (SPEC-13 §7.4)."""
    rule = documents_svc.removal_date(session, row)
    soon = _today() + timedelta(days=KEEP_DAYS) if row.kept_until is None else rule
    if (day := max(rule, before or rule, soon)) > rule:
        row.kept_until = day


def leaving(session: Session, plan: dict, here: Here, *, coming: bool = False) -> dict:
    """The archive's files that are here and that the retention rule (D-196) removes
    within KEEP_DAYS, each with its day. With `coming`, also those that the import
    will bring, on the day it will give them."""
    def ends(start: str | None, end: str | None):
        return SimpleNamespace(start_date=start, end_date=end)
    soon = _today() + timedelta(days=KEEP_DAYS)
    heads = {t["id"]: t for t in plan["trips"]}
    local = {i: found for i, _, _, _ in plan["documents"] if (found := here.find("document", i)[0])}
    ours = {found for i, _, t, _ in plan["documents"] if coming and i not in local
            and (found := here.find("trip", t)[0] if t else None)}

    def rows(model, ids: set[str]) -> dict:
        ids = sorted(ids)
        return {r.id: r for at in range(0, len(ids), CHUNK)
                for r in session.query(model).filter(model.id.in_(ids[at:at + CHUNK]))}
    files, trips = rows(Document, set(local.values())), rows(Trip, ours)
    out = []
    for i, name, trip_id, uploaded in plan["documents"]:
        if i in local:
            doc = files[local[i]]
            on = documents_svc.removal_date(session, doc)
            head = heads.get(trip_id)
            if (coming and doc.trip_id is None and head is not None and not head["problem"]
                    and here.find("trip", trip_id) == (None, False)):
                # It gets its trip, whose date can only make it stay longer.
                on = max(on, documents_svc.keep_until(ends(head["start"], head["end"]), doc.created_at))
            if coming and doc.kept_until is None:
                on = max(on, soon)
            name = doc.filename or name
        elif coming:
            head = heads.get(trip_id)
            trip = trips.get(here.find("trip", trip_id)[0]) if trip_id else None
            if trip is None and head is not None and not head["problem"]:
                trip = ends(head["start"], head["end"])
            on = max(documents_svc.keep_until(trip, _uploaded(uploaded)), soon)
        else:
            continue
        if on <= soon:
            out.append((on.isoformat(), name))
    out.sort()
    return {"files": [[name, on] for on, name in out[:NAMED]], "more": max(0, len(out) - NAMED)}


def _today() -> date:
    return datetime.now(timezone.utc).date()             # the retention job's day


def _uploaded(text: str | None) -> datetime:
    """When they got a file, which its keeping time counts from."""
    try:
        at = when(text)
    except Unfit:
        at = None
    return at or datetime.now(timezone.utc)


def preview(session: Session, user: User, plan: dict) -> dict:
    """All that the preview's page needs of `plan`, and no more: the page is opened
    as often as someone likes. What the import does is decided again when it runs."""
    here, left_out = Here(session, user, plan), Counter()
    for t in plan["trips"]:
        left_out.update(t["left_out"])
    out = offer(session, user, plan, here)
    return {**{k: plan[k] for k in ("username", "exported_at", "shared", "count", "unknown")}, **out,
            "me": (plan["me"] or {}).get("name") or "", "left_out": left_out,
            "leaving": leaving(session, plan, here, coming=True)}


_ON_PAGE = ("name", "start", "end", "cancelled", "items", "expenses", "problem")


def offer(session: Session, user: User, plan: dict, here: Here) -> dict:
    """What the preview shows and asks. The defaults keep what they have."""
    trips = []
    for t in plan["trips"]:
        local, gone = here.find("trip", t["id"])
        trips.append({**{k: t[k] for k in _ON_PAGE}, "local": local, "gone": gone and local is None,
                      "copied": here.copy("trip", t["id"])})
    ids = [t["local"] for t in trips if t["local"]]
    names = {i: name for at in range(0, len(ids), CHUNK) for i, name in session.query(
        Trip.id, Trip.name).filter(Trip.id.in_(ids[at:at + CHUNK]))}
    for t in trips:                      # theirs may have another name than the file's
        t["here"] = names.get(t["local"])
    # The archive's own values. What is here beside them is asked each time the page is
    # shown (`beside`): they may fill something in while it is open.
    values = [{"key": k, "theirs": shown(k, b), "is": seen("", k, b)}
              for k, b in _theirs(plan).items() if b]
    people = [{**{k: p[k] for k in ("person", "name", "in_household")}, "local": m.local is not None, "known": m.row and m.row.display_name,
               "same": m.sure, "came": m.came, "gone": m.gone, "namesake": m.namesake}
              for p, m in zip(plan["people"], match_people(session, user, plan, here))]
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
            "came": here.same or here.profile_came(), "rewritten": len(rewritten(session, plan, here))}


def beside(session: Session, user: User, offer: dict, token: str) -> list[dict]:
    """The archive's values next to what they have now, and which is ticked."""
    mine, theirs, out = _mine(session, user), {v["key"]: v for v in offer["values"]}, []
    for key, label in VALUES.items() if mine else ():
        a, b = mine[key], theirs.get(key)
        # Homes and preferences are lists: two that are filled in may differ,
        # so ask. Once it all came over, an empty one was emptied here.
        if b is None or key in (*_TRAVELLER, "look") and seen("", key, a) == b["is"]:
            continue
        # Taking it deletes what another account left there, so they tick it themselves (D-294).
        notice = mine["notice"].get(key)
        out.append({"key": key, "label": label, "mine": shown(key, a) if a else "", "theirs": b["theirs"],
                    "has": bool(a),      # always for the theme, whose default looks chosen (D-295)
                    "notice": notice, "use": not a and not offer["came"] and not notice,
                    "seen": seen(token, key, mine["whole"][key])})
    return out


def _people_of(session: Session, user: User) -> list[TravelerIdentity]:
    """Those without a login whom this person made or whose household they manage.
    Never a name that a joined trip came with (SPEC-14 §6.1)."""
    return session.query(TravelerIdentity).filter(
        scope.own_people(), (TravelerIdentity.owner_id == user.id) & TravelerIdentity.household_id.is_(None)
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
    seen: dict[str, str] = field(default_factory=dict)   # what the page showed they had (`seen`)
    again: bool = False                  # bring back what they deleted, besides trips
    copies: set[int] = field(default_factory=set)        # trips here already, to have twice
    journal: bool = False                # a second copy of entries that say something else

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
        self.here = Here(session, self.user, plan)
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
        # As the session that started it, not whichever carries it on (SPEC-17 §3.2).
        user.passed_second_step = self.state.get("proven") is True
        return user

    def _count(self, kind: str, what: str, n: int = 1) -> None:
        row = self.state["did"].setdefault(kind, {})
        row[what] = row.get(what, 0) + n

    def _commit(self) -> None:
        self.s.commit()
        self.s.expunge_all()             # or a large account would all stay in memory
        self._step()

    def _remember(self, kind: str, pairs: list[tuple[str, str]],
                  claims: dict[str, list[list[str]]] | None = None) -> None:
        """The `origins` rows for what was just made: its id there, and the ones it
        had before that, so a third server can still tell. A row that says the same
        id is something of theirs that still exists is left alone: another file can
        carry the same ids, and two rows of one file can too."""
        rows: dict[tuple[str, str], str] = {}
        for origin, local in pairs:
            rows.setdefault((self.plan["server_id"], origin), local)
        for origin, local in pairs:
            for server, i in (self.here.claims(kind, origin) if claims is None
                              else claims.get(origin, ())):
                rows.setdefault((server, i), local)
        todo = list(rows.items())
        for at in range(0, len(todo), CHUNK):
            some = todo[at:at + CHUNK]
            known = {(o.server_id, o.origin_id): o for o in self.s.query(Origin).filter(
                Origin.user_id == self.user_id, Origin.via == VIA, Origin.kind == kind,
                Origin.origin_id.in_({i for (_, i), _ in some}))}
            for (server, i), local in some:
                row = known.get((server, i))
                if row is None:
                    self.s.add(Origin(user_id=self.user_id, via=VIA, kind=kind, origin_id=i,
                                      server_id=server, local_id=local))
                elif not self.here.alive(kind, row.local_id):
                    row.local_id = local

    def _wanted(self, kind: str, origin: str) -> bool:
        """Is this one to be made? Counts the ones that aren't."""
        local, gone = self.here.find(kind, origin)
        if local is None and (not gone or self.choices.again):
            return True
        self._count(kind, "here" if local else "gone")
        return False

    def _made(self, kind: str, build: Callable[[], object]):
        """What `build` makes of one row of the file, or None, counted, when that
        doesn't fit: also for a reason nobody thought of."""
        try:
            return build()
        except Unfit:
            pass
        except Exception as ex:
            self._odd(kind, ex)
        self._count(kind, "unfit")
        return None

    @staticmethod
    def _odd(kind: str, ex: Exception) -> None:
        """Go on after an error nobody expected, unless the server itself failed."""
        if isinstance(ex, Stopped) or outage(ex):
            raise ex
        log.warning("import: a %s didn't fit (%s)", kind, type(ex).__name__)

    def _add_all(self, kind: str, rows: list[tuple[str, list]]) -> None:
        """(archive id, [the row, and what hangs on it]), a chunk at a time. Of a
        chunk the database refuses, one at a time, so that only the bad row stays out."""
        for at in range(0, len(rows), CHUNK):
            some = rows[at:at + CHUNK]
            if not self._add(kind, some):
                for one in some:
                    if len(some) == 1 or not self._add(kind, [one]):
                        self._count(kind, "unfit")

    def _add(self, kind: str, some: list[tuple[str, list]]) -> bool:
        self._begin()
        try:
            for _, made in some:
                self.s.add_all(made)
            pairs = [(origin, made[0].id) for origin, made in some]
            self._remember(kind, pairs)
            self.s.commit()
        except Exception as ex:
            self.s.rollback()
            self.s.expunge_all()
            self._odd(kind, ex)
            return False
        self.s.expunge_all()
        for origin, local in pairs:
            self.here.added(kind, origin, local)
        self._count(kind, "added", len(some))
        self._step()
        return True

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
            detail=", ".join(f"{did.get(k, {}).get('added', 0) + did.get(k, {}).get('copied', 0)} {label}" for k, label in (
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
        taken = {n for (n,) in self.s.query(TravelerIdentity.display_name)
                 .filter(TravelerIdentity.owner_id == user.id, scope.own_people())}
        # Kept with the import, so that carrying on brings in those a stop left out.
        household = self.state.setdefault("household", [])
        for p, m in zip(self.plan["people"], match_people(self.s, user, self.plan, self.here)):
            if done.get(p["person"]) in living:
                continue
            if m.local is not None:
                done[p["person"]] = m.local.id
                self._count("person", "here")
                continue
            needed = any(n in self.choices.trips or n in self.choices.copies for n in p["trips"])
            # A trip that needs one of two who share a name asks again.
            if not needed and (not p["full"] or m.came and not (self.choices.again and m.gone)):
                continue
            row = m.row if p["person"] in self.choices.same else None
            if row is not None:
                self._count("person", "matched")
                if p["full"] and not m.ours:             # or what they emptied here comes back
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
            self._remember("person", [(m.id, str(row.id))], {m.id: p["origins"]})
            self.s.flush()
        self._commit()
        self._to_household()

    def _to_household(self) -> None:
        """The household's own rules decide: a manager, room for one more, and no
        two of a name (SPEC-16 §6)."""
        from app import households
        ids = self.state["household"]
        while ids:
            user = self._begin()
            person = self.s.get(TravelerIdentity, ids[0])
            if person is not None and person.household_id is None:    # else it was the last thing done
                try:
                    households.bring_in(self.s, user, person.id)
                    self._count("person", "household")
                except households.Refused as why:
                    self.s.rollback()
                    self.state["notes"].append(f"Not added to your household: {why}")
            del ids[0]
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
                TravelerIdentity.household_id.is_(None), scope.no_account(), scope.own_people(),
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
        except Exception as ex:
            if not isinstance(ex, Unfit):
                self._odd("person", ex)
            self._count("person", "unfit")
            return
        # What an account left for them stays that account's: never added to, and never
        # replaced here, since nobody chose to delete it (D-294).
        kept = set()

        def theirs(part: str, has) -> bool:
            if has and who.profile_hidden(row, None, part):
                kept.add(part)
                return False
            return bool(has)
        if theirs("details", any(values.values())):
            for key, value in values.items():
                if value and not getattr(row, key):
                    setattr(row, key, value)
        if theirs("homes", homes) and not self.s.query(
                HomeProfile.id).filter(HomeProfile.traveler_id == row.id).first():
            self.s.add_all(homes)
        for model, profile in profiles:
            part = "preferences" if model is DiscoveryProfile else "packing"
            if theirs(part, profile) and not self.s.query(model.id).filter(
                    model.traveler_id == row.id).first():
                self.s.add(profile)
                who.profile_saved(self.s, row.id, None, part)
        if kept:
            self.state["notes"].append(
                f"Another account kept some of what is saved for {row.display_name}. Anything it entered "
                "is that person's, so the archive's wasn't added there.")
        self.s.flush()

    # ------------------------------------------------------------------ packing
    def _packing(self) -> None:
        doc, links = self.r.json("profile/packing.json", "packing"), Links()

        def each(kind: str, rows: list[dict], build) -> None:
            made = []
            for row in rows:
                if self._wanted(kind, row["id"]) and (new := self._made(kind, lambda: build(row))):
                    made.append((row["id"], new))
            self._add_all(kind, made)

        def item(i: dict) -> list:
            within(i["volume_l"], 0, 50)                 # as app/trips/packing_settings.py
            within(i["quantity"], 0, 9999)
            return [make(InventoryItem, **plain(
                i, "type_key", "label", "category", "tags", "quantity", "must_have", "volume_l",
                "brand", "notes", "enabled", "kind", "reorder_threshold"),
                usage_rate=links.loose(i["usage_rate"], {}), reorder_url=links.url(i["reorder_url"]))]

        def plain(row: dict, *keys: str) -> dict:
            return {**{k: row[k] for k in keys}, "id": new_id(), "user_id": self.user_id,
                    "created_at": when(row["created_at"]), "updated_at": when(row["updated_at"])}
        each("bag", doc["bags"], lambda b: [make(
            Bag, **plain(b, "label", "kind", "capacity", "enabled"))])
        each("inventory", doc["inventory"], item)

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
        copy = local is not None and n in self.choices.copies and not head["problem"] \
            and self.here.copy("trip", head["id"]) is None
        if local is not None and not copy:
            self._count("trip", "here")
            return
        if not copy and n not in self.choices.trips or head["problem"]:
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
            if copy:
                made.trip.name = made.trip.name[:200 - len(SECOND)] + SECOND
            self._write_trip(user, doc, made, refs, me, copy)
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
            if outage(ex):
                raise
            self._count("trip", "failed")
            self.state["failed"].append({"n": n, "name": head["name"], "why": type(ex).__name__})
            self._step()
            return
        if copy:                         # what else the archive has stays with their first
            self.here.added("trip" + _COPY, doc["id"], made.trip.id)
        else:
            self.here.added("trip", doc["id"], made.trip.id)
            for origin, act in made.activities:
                self.here.added("activity", origin, act.id)
            self.new_trips.add(made.trip.id)
        self._count("trip", "copied" if copy else "added")
        for key, count in made.here.items():
            self._count("in_trips", key, count)
        for currency, total in made.totals.items():
            totals = self.state["totals"]
            totals[currency] = str(Decimal(totals.get(currency, "0")) + Decimal(total))
        self.state["trips"].append({"id": made.trip.id, "name": made.trip.name})
        self._commit()

    def _write_trip(self, user: User, doc: dict, made: TripRows, refs: dict[str, int],
                    me: str | None, copy: bool) -> None:
        self.s.add(made.trip)
        self.s.flush()
        # From that flush on nobody else writes. A trip file imported since the
        # first look shows now.
        kind = "trip" + _COPY if copy else "trip"
        names = {(self.plan["server_id"], doc["id"])}
        if not copy:
            names |= {(server, i) for server, i in self.here.claims("trip", doc["id"])}
        names = {(server, i) for server, i in names if server}
        for server, i, local in self.s.query(
                Origin.server_id, Origin.origin_id, Origin.local_id).join(
                Trip, Trip.id == Origin.local_id).filter(
                Origin.user_id == user.id, Origin.via == VIA, Origin.kind == kind,
                Origin.origin_id.in_({i for _, i in names}), Trip.owner_id == user.id):
            # One this run made can only be another trip of the same file.
            if (server, i) in names and local not in self.new_trips:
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
        self._remember(kind, [(doc["id"], made.trip.id)])
        if not copy:                     # a second copy is a trip of its own from here on
            self._remember("activity", [(origin, act.id) for origin, act in made.activities],
                           {a["id"]: claims(a) for a in doc["timeline"]})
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
        same: list[tuple[str, str]] = []
        making, twins = set(), []        # places of one key, of which the first may not fit

        def here_too(p: dict) -> None:
            # The same place, saved here too: theirs stays as it is.
            self._count("place", "here")
            same.append((p["id"], keys[p["place_key"]]))
        for p in doc["places"]:
            if self.maps.get("place", p["id"]) is None and p["place_key"] in keys:
                here_too(p)
            elif p["place_key"] in making and self.maps.get("place", p["id"]) is None:
                twins.append(p)
            elif self._wanted("place", p["id"]):
                row = self._made("place", lambda: self._place(p, links))
                if row is not None:
                    making.add(row.place_key)
                    rows.append((p["id"], [row]))
        self._add_all("place", rows)
        keys = {r.place_key: r.id for i, (r,) in rows if self.maps.get("place", i)}
        for p in twins:
            if p["place_key"] in keys:
                here_too(p)
            else:
                self._count("place", "unfit")
        self._begin()
        self._remember("place", same)
        self._commit()
        for origin, local in same:
            self.here.added("place", origin, local)
        self._filings([(local, f) for p in doc["places"]
                       if (local := self.maps.get("place", p["id"])) for f in p["filed_to"]])
        lists = []
        for lst in doc["lists"]:
            if self._wanted("list", lst["id"]) and (
                    made := self._made("list", lambda: self._list(lst))):
                lists.append((lst["id"], made))
        self._add_all("list", lists)

    def _list(self, lst: dict) -> list:
        row = make(PlaceList, id=new_id(), owner_id=self.user_id, name=lst["name"],
                   emoji=lst["emoji"], description=lst["description"],
                   position=lst["position"], source=lst["source"],
                   created_at=when(lst["created_at"]), updated_at=when(lst["updated_at"]))
        members = {self.maps.get("place", m["place_id"]): m for m in lst["places"]}
        members.pop(None, None)
        return [row, *(make(
            PlaceListMember, id=new_id(), owner_id=self.user_id, list_id=row.id, place_id=pid,
            position=m["position"], added_at=when(m["added_at"])) for pid, m in members.items())]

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
                if (trip not in self.new_trips or (place, trip) in there
                        or not self.here.alive("place", place)):
                    continue
                row = self._made("filing", lambda: make(
                    SavedPlaceFiling, id=new_id(), owner_id=self.user_id, place_id=place,
                    trip_id=trip, activity_id=self.maps.get("activity", f["activity_id"]),
                    created_at=when(f["filed_at"])))
                if row is not None:
                    there.add((place, trip))
                    self.s.add(row)
            self._commit()

    # ------------------------------------------------------------------ journal
    def _attach(self, model, kind: str, rows: list[dict]) -> None:
        """What came over earlier without its trip, now that this run made the
        trip. Only an empty link is filled in, and a file never goes sooner for it."""
        late = [(local, trip) for r in rows if r["trip_id"]
                and (trip := self._trip_of(r["trip_id"])) in self.new_trips
                and (local := self.maps.get(kind, r["id"]))]
        for at in range(0, len(late), CHUNK):
            self._begin()
            for local, trip in late[at:at + CHUNK]:
                row = self.s.get(model, local)
                if row is None or row.owner_id != self.user_id or row.trip_id is not None:
                    continue
                before = documents_svc.removal_date(self.s, row) if model is Document else None
                row.trip_id = trip
                if before:
                    _settle(self.s, row, before)
            self._commit()

    def _journal(self) -> None:
        entries, links = self.r.json("journal.json", "journal")["entries"], Links()
        self._attach(JournalEntry, "journal", entries)
        again = rewritten(self.s, self.plan, self.here) if self.choices.journal else set()
        self.s.commit()
        rows, second, ids = [], [], {}
        for e in entries:
            if e["id"] not in again and not self._wanted("journal", e["id"]):
                continue
            row = self._made("journal", lambda: self._entry(e, links))
            if row is None:
                continue
            if e["trip_id"] and row.trip_id is None:
                self._count("journal", "loose")
            if e["id"] in again:
                row.duplicated_from = self.maps.get("journal", e["id"])
                second.append((e["id"], [row]))
                continue
            ids[e["id"]] = row
            rows.append((e["id"], [row]))
        for e in entries:
            if e["id"] in ids and e["duplicated_from"]:
                twin = ids.get(e["duplicated_from"])
                ids[e["id"]].duplicated_from = (
                    twin.id if twin else self.maps.get("journal", e["duplicated_from"]))
        self._add_all("journal", rows)
        self._add_all("journal" + _COPY, second)

    def _entry(self, e: dict, links: Links) -> JournalEntry:
        entry_date = a_day(e["entry_date"])
        if entry_date is None:
            raise Unfit("It has a date Run·dere can't use")
        return make(JournalEntry, id=new_id(), owner_id=self.user_id, entry_date=entry_date,
                    captured_at=when(e["captured_at"]), captured_tz=valid_zone(e["captured_tz"]),
                    trip_id=self._trip_of(e["trip_id"]), body=e["body"],
                    values=links.loose(e["values"], shapes.JOURNAL_VALUES), source=e["source"],
                    created_at=when(e["created_at"]), updated_at=when(e["updated_at"]),
                    **place_columns(e["place"]))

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
            row = self._made("capture", lambda: self._capture(c, links, groups, now))
            if row is not None:
                rows.append((c["id"], [row]))
        self._add_all("capture", rows)

    def _capture(self, c: dict, links: Links, groups: dict, now: str) -> TravelItem:
        payload = links.loose(c["payload"], {})
        if bad_payload(payload):
            raise Unfit("It isn't in the form Run·dere uses")
        given = {k: day(v) for k, v in c["given"].items() if v and day(v)}
        confidence = c["confidence"]
        return make(
            TravelItem, id=new_id(), owner_id=self.user_id, item_type=payload["item_type"],
            schema_version="1.5.0",
            booking_group_id=c["group"] and groups.setdefault(c["group"], new_id()),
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

    # ------------------------------------------------------------------ documents
    def _documents(self) -> None:
        """Each file as if it were uploaded now: its type, the virus scan, their
        room (D-196). It goes into their own folder, looked for among their own
        files only, so nobody learns that someone else has the same one."""
        doc = self.r.json("documents/index.json", "documents")["documents"]
        self._attach(Document, "document", doc)
        self._stay(doc)
        self._begin()
        off = documents_svc.status(self.s)[1]
        self.s.commit()
        for d in doc:
            if d["path"] is None:                        # deleted there too, or missing (D-295)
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
            # Not holding their row: a scan can take a minute. After it the account is
            # looked at again, and held until its file and its row are both there.
            user = self._begin()
            self.s.commit()
            try:
                row, created = documents_svc.save(self.s, user, data, name, source="import",
                                                  trip_id=self._trip_of(d["trip_id"]),
                                                  scanned=self._begin)
                if created:
                    row.created_at = _uploaded(d["uploaded_at"])
                _settle(self.s, row)
                self._remember("document", [(d["id"], row.id)])
                local = row.id
                self._commit()
                self.here.added("document", d["id"], local)
                self._count("document", "added" if created else "here")
            except documents_svc.Refused:
                self.s.rollback()
                self._count("document", "refused")
                self._step()
            except documents_svc.Unavailable:            # no scanner, no files
                self.s.rollback()
                off = "stopped"
                self._count("document", "skipped")
            except Exception as ex:
                self.s.rollback()
                self.s.expunge_all()
                self._odd("document", ex)
                self._count("document", "refused")
                self._step()

    def _stay(self, doc: list[dict]) -> None:
        """How long the archive's files that are here already stay."""
        ids = [local for d in doc if d["path"] and (local := self.maps.get("document", d["id"]))]
        for at in range(0, len(ids), CHUNK):
            self._begin()
            for row in self.s.query(Document).filter(Document.id.in_(ids[at:at + CHUNK]),
                                                     Document.owner_id == self.user_id):
                _settle(self.s, row)
            self._commit()

    # ------------------------------------------------------------------ their own values
    def _profile(self) -> None:
        """The values they chose to take from the archive, and no other."""
        from app import acting
        user = self._begin()
        if user.traveler_id is None:
            self.s.commit()
            return
        theirs, links = _theirs(self.plan), Links()
        done = {k for k, label in VALUES.items() if label in self.state["values"]}   # by a run that stopped
        want = {k for k in self.choices.values if k in VALUES and theirs[k]} - done
        doc = self.r.json("profile/traveller.json", "traveller")
        try:
            me = acting.hold_own(self.s, user)       # still theirs, until this is saved (D-294)
            # Held, so nothing changes any more: is it still what the page showed?
            now = _mine(self.s, user)["whole"]
            stale = {k for k in want if self.choices.seen.get(k) != seen(self.state["token"], k, now[k])}
            want -= stale
            values = traveller_values(doc["traveller"]) if doc["traveller"] else {}
            for part in sorted({_PART[k] for k in want if k in _PART}):
                who.start_over(self.s, me, user.id, part)
                who.profile_saved(self.s, me.id, user.id, part)
            for key in want & set(_TRAVELLER):
                setattr(me, key, values[key])
            if "homes" in want:
                rows = home_rows(doc["homes"], me.id)
                self.s.query(HomeProfile).filter(HomeProfile.traveler_id == me.id).delete(
                    synchronize_session=False)
                self.s.add_all(rows)
            for key, model in (("discovery", DiscoveryProfile), ("packing", PackingProfile)):
                if key not in want:
                    continue
                source = (self.r.json("profile/discovery.json", "discovery") if key == "discovery"
                          else self.r.json("profile/packing.json", "packing"))["profile"]
                row = profile_row(model, source, me.id, links)
                self.s.query(model).filter(model.traveler_id == me.id).delete(
                    synchronize_session=False)
                self.s.add(row)
            self.s.flush()
            if stale:
                self.state["notes"].append(
                    "Yours stays, because it changed after the preview was shown: "
                    + ", ".join(VALUES[k] for k in VALUES if k in stale) + ".")
        except Exception as ex:
            self.s.rollback()
            if not isinstance(ex, Unfit):
                self._odd("profile", ex)
            self.state["notes"].append("Your own details in the archive weren't in the form Run·dere "
                                       "uses, so yours stay as they are.")
            user, want = self._begin(), set()
        if "look" in want:
            look = theirs["look"]
            user.ui_theme, user.scenery = look["theme"], look["scenery"]
            user.theme_every, user.theme_fallback = look["theme_every"], look["theme_fallback"]
        self.state["values"] = [VALUES[k] for k in VALUES if k in want | done]
        self._remember(ME, [(ME, str(user.traveler_id))], {ME: self.plan["me_origins"]})
        self._commit()


# Why a capture waited there that is still so here. The other reasons were about
# that server's trips, or AirTrail and AdventureLog.
_ABOUT_THE_TEXT = ("low_confidence", "missing_time", "missing_timezone", "missing_passenger_list",
                   "missing_travel_date", "missing_capture_context", "route_unparsed",
                   "unknown_type", "segment_count_mismatch", "ai_off")


class _Already(Exception):
    """The trip came some other way while this ran."""
