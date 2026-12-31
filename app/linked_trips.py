"""Run·dere — a trip on another server that someone here joined (SPEC-14 §6, D-272).

The guest's side of app/trip_links.py. The host's trip is copied to an ordinary trip row
with `source = "linked"`, which app/scope.py lets one person see and nobody change. This
module makes the copy, keeps it like the host's and removes it. app/link_client.py asks
the host and answers for what it sent.

**The network is never waited for with the database open.** Each refresh is: claim the
link and commit; ask, with no session; then one short transaction that takes the row's
lock, checks the claim is still its own, and writes. Leaving takes the claim away, so an
answer that comes in afterwards finds nothing to write to.

**A host can only reach its own copy.** What it calls a row is looked up in `origins`
among the rows of this copy and nowhere else, whatever it sends: a reference that is
another trip's is left out, and a different trip than the one joined is refused.

**The credential** is made here, encrypted and bound to its row (D-151), and sent only to
the address the invitation named. It is in no log, error, page, export or event.
"""
from __future__ import annotations

import logging
import secrets
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import NoReturn

from sqlalchemy import insert, or_, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app import demo, link_client, scope, secretbox, server_identity
from app.auth import RateLimiter
from app.config import settings
from app.link_client import HostError
from app.models import (AccountEvent, LinkedTrip, Origin, TravelerIdentity, Trip, TripActivity,
                        TripActivityTraveler, TripTraveler, User)
from app.trip_links import digest

log = logging.getLogger("rundere.links")

JOINING, OK, UNREACHABLE = "joining", "ok", "unreachable"
REFUSED, CHANGED, ENDED = "refused", "changed", "ended"

VIA = "link"                             # origins.via
KIND = "linked_trip"                     # what a credential's ciphertext is bound to (D-151)
MAX_PER_PERSON = 100
LEASE = timedelta(seconds=90)            # longer than any exchange, and the write after it
FRESH = timedelta(minutes=5)             # a copy younger than this isn't asked for again (§6.3)
BACKOFF = (timedelta(minutes=15), timedelta(hours=1), timedelta(hours=6), timedelta(days=1))
OVER_DAYS, SOON_DAYS = 30, 7
NOTICE_DAYS = 30                         # how long the news that a trip ended waits
JOIN_DAYS = 8                            # an invitation's 7 days, and one to be sure

# How often one person makes this server ask another (D-293): at an address they typed
# (looking at an invitation, joining), and apart from that for trips they already joined
# (opening an old copy, "Try again"). So an app that opens trips never blocks Join.
ask_limiter = RateLimiter(20, 10 * 60)
refresh_limiter = RateLimiter(60, 10 * 60)
edit_limiter = RateLimiter(120, 10 * 60)  # changes sent to a joined trip's host (§9)
PER_PERSON = 2                           # of link_client.MAX_AT_ONCE, the background included
_asking: dict[str, int] = {}
_asking_lock = threading.Lock()


class Refused(Exception):
    """Told to the person."""


class _NoTurn(Refused):
    """Two of theirs are under way."""


class AlreadyJoined(Exception):
    def __init__(self, trip_id: str):
        super().__init__("already joined")
        self.trip_id = trip_id


class _Changed(Exception):
    """Another server answers at this address."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    return dt.replace(tzinfo=timezone.utc) if dt is not None and dt.tzinfo is None else dt


def joining() -> bool:
    """Can people here join trips on other servers (§8)? With sign-in off a copy would be
    nobody's, and without a secrets key a credential could only be stored in the open."""
    return bool(settings.links_join and settings.auth_required and not demo.enabled()
                and secretbox.available())


def _count(limiter: RateLimiter, user_id: str) -> None:
    """One more request this person caused, or Refused."""
    with _asking_lock:                   # the limiter alone would miss some of two at once
        allowed = limiter.allow(user_id)
    if not allowed:
        raise Refused(TOO_MANY)


@contextmanager
def _turn(user_id: str):
    """One of the two places a person has, so that nobody's slow hosts take every place."""
    with _asking_lock:
        if _asking.get(user_id, 0) >= PER_PERSON:
            raise _NoTurn(BUSY_HERE)
        _asking[user_id] = _asking.get(user_id, 0) + 1
    try:
        yield
    finally:
        with _asking_lock:
            _asking[user_id] -= 1
            if not _asking[user_id]:
                del _asking[user_id]


def _event(session: Session, link: LinkedTrip, action: str) -> None:
    """In the person's own log, with the server's address and nothing it said."""
    session.add(AccountEvent(user_id=link.user_id, actor_id=link.user_id, action=action,
                             detail=link_client.host_name(link.host_url)[:255]))


# --------------------------------------------------------------------------- the credential
def _aad(link: LinkedTrip) -> bytes:
    return secretbox.aad_for(link.id, link.user_id, KIND)


def _credential(link: LinkedTrip) -> str | None:
    """None when it can't be read: the key it was stored with is gone."""
    try:
        return secretbox.decrypt(link.credential_ct, _aad(link)) if link.credential_ct else None
    except secretbox.SecretError:
        return None


def rotate(session: Session, newest: str) -> int:
    """Re-encrypt every credential with the newest key (`cli secrets-rotate`)."""
    n = 0
    for link in session.query(LinkedTrip).filter(LinkedTrip.credential_ct.isnot(None)):
        if secretbox.key_id(link.credential_ct) != newest:
            link.credential_ct = secretbox.encrypt(
                secretbox.decrypt(link.credential_ct, _aad(link)), _aad(link))
            n += 1
    return n


# --------------------------------------------------------------------------- one at a time
def _claim(session: Session, link_id: str) -> str | None:
    """The right to ask the host and write the copy, or None while someone else has it.
    It runs out by itself, so a process that died doesn't keep it."""
    token, now = secrets.token_hex(16), _now()
    got = session.query(LinkedTrip).filter(
        LinkedTrip.id == link_id,
        or_(LinkedTrip.claim_until.is_(None), LinkedTrip.claim_until < now)).update(
        {"claim": token, "claim_until": now + LEASE}, synchronize_session=False)
    session.commit()
    return token if got else None


def _hold(session: Session, link_id: str, token: str) -> LinkedTrip | None:
    """The link, locked until the caller commits, if the claim is still `token`. The
    UPDATE comes before any read: it takes the row's lock on Postgres and the write lock
    on SQLite, so what is read next is current on both."""
    session.rollback()
    got = session.query(LinkedTrip).filter(
        LinkedTrip.id == link_id, LinkedTrip.claim == token).update(
        {"claim_until": _now() + LEASE}, synchronize_session=False)
    if not got:
        session.rollback()
        return None
    return session.get(LinkedTrip, link_id, populate_existing=True)


def _release(link: LinkedTrip) -> None:
    link.claim = link.claim_until = None


def _discard(session: Session, link_id: str, token: str) -> None:
    """Forget a link nothing came of."""
    if _hold(session, link_id, token) is not None:
        session.query(LinkedTrip).filter(LinkedTrip.id == link_id).delete(
            synchronize_session=False)
        session.commit()


# --------------------------------------------------------------------------- when to ask again
def _day(text: str | None) -> date | None:
    try:
        return date.fromisoformat(text or "")
    except ValueError:
        return None


def _next(trip: Trip | None, now: datetime) -> datetime | None:
    """§6.3: hourly while the trip is under way or starts within a week, every 6 hours
    otherwise, not at all once it has been over for 30 days."""
    start, end = (_day(trip.start_date), _day(trip.end_date)) if trip else (None, None)
    last, first, today = end or start, start or end, now.date()
    if last and last < today - timedelta(days=OVER_DAYS):
        return None
    near = (first and last and trip.cancelled_at is None
            and first - timedelta(days=SOON_DAYS) <= today <= last + timedelta(days=1))
    return now + timedelta(hours=1 if near else 6)


def _failed(session: Session, link_id: str, token: str, ex: HostError) -> str:
    """Write down that the host gave no trip. The copy stays as it is, unless the host
    said that it ended."""
    link = _hold(session, link_id, token)
    if link is None:
        return "skipped"
    now = _now()
    _release(link)
    if ex.code == link_client.CROWDED:               # nobody was asked
        session.commit()
        return "skipped"
    if ex.code == link_client.ENDED:
        _ended(session, link)
        return "ended"
    link.tried_at, link.last_error = now, ex.code
    if ex.code == link_client.UNKNOWN:
        # Asking on would only tell the host's log that we're here. The copy stays, and
        # so does the credential: the answer may be a proxy's in front of the host, and
        # the person can try again.
        if link.state not in (JOINING, REFUSED):
            link.state = REFUSED
            _event(session, link, "link_refused")
        link.next_at = None
        session.commit()
        return "refused"
    link.failures += 1
    if link.state != JOINING:
        link.state = UNREACHABLE
    wait_for = BACKOFF[min(link.failures, len(BACKOFF)) - 1]
    if ex.retry_after:
        wait_for = max(wait_for, timedelta(seconds=ex.retry_after))
    trip = session.get(Trip, link.trip_id) if link.trip_id else None
    link.next_at = now + wait_for if trip is None or _next(trip, now) else None
    session.commit()
    return "failed"


def _ended(session: Session, link: LinkedTrip) -> None:
    """410: the copy and the credential go. The row stays, as the notice to the person."""
    from app.trips.purge import purge_trip
    trip = session.get(Trip, link.trip_id) if link.trip_id else None
    link.trip_id = None                  # first, or purge_trip takes the link too
    link.credential_ct = link.invite_hash = link.etag = link.next_at = link.last_error = None
    link.costs = link.places = None
    link.state, link.tried_at = ENDED, _now()
    session.flush()
    if trip is not None and scope.is_linked(trip):
        purge_trip(session, trip, link_id=link.id)
    _event(session, link, "link_ended")
    session.commit()


# --------------------------------------------------------------------------- the copy
def _origins(session: Session, link: LinkedTrip, kind: str, local_ids) -> dict[str, Origin]:
    """{the host's reference: its row} for these rows of the copy, and no others."""
    return {o.origin_id: o for o in session.query(Origin).filter(
        Origin.user_id == link.user_id, Origin.via == VIA,
        Origin.server_id == link.host_server_id, Origin.kind == kind,
        Origin.local_id.in_(local_ids))}


def _origin(link: LinkedTrip, kind: str, ref: str, local_id, version=None) -> Origin:
    return Origin(user_id=link.user_id, via=VIA, server_id=link.host_server_id, kind=kind,
                  origin_id=ref, local_id=str(local_id), version=version)


def _copy(session: Session, link: LinkedTrip, ref: str) -> Trip:
    """The local trip for this link, made the first time."""
    if link.trip_id:
        trip = session.get(Trip, link.trip_id, populate_existing=True)
        if trip is None or not scope.is_linked(trip) or trip.owner_id != link.user_id:
            raise HostError(link_client.BAD_ANSWER)
        if ref not in _origins(session, link, "trip", [trip.id]):
            raise HostError(link_client.BAD_ANSWER)      # not the trip that was joined
        return trip
    known = session.query(Origin.local_id).filter_by(
        user_id=link.user_id, via=VIA, server_id=link.host_server_id, kind="trip",
        origin_id=ref).scalar()
    if known is not None:
        other = session.query(LinkedTrip).filter_by(trip_id=known).one_or_none()
        if other is None or other.state != REFUSED:
            raise AlreadyJoined(known)
        # Invited again after the first link stopped working: the same copy goes on,
        # with the journal entries that point at it.
        session.query(TravelerIdentity).filter(TravelerIdentity.link_id == other.id).update(
            {"link_id": link.id}, synchronize_session=False)
        link.places = other.places
        session.query(LinkedTrip).filter(LinkedTrip.id == other.id).delete(
            synchronize_session=False)
        session.expunge(other)
        link.trip_id = known
        session.flush()
        return session.get(Trip, known, populate_existing=True)
    trip = Trip(id=str(uuid.uuid4()), name="Trip", source=scope.LINKED, owner_id=link.user_id)
    session.add_all([trip, _origin(link, "trip", ref, trip.id)])
    link.trip_id = trip.id
    session.flush()
    return trip


def _set(row, **wanted) -> bool:
    """Write what differs, so a row nothing happened to keeps its `updated_at`."""
    changed = {k: v for k, v in wanted.items() if getattr(row, k) != v}
    for k, v in changed.items():
        setattr(row, k, v)
    return bool(changed)


def _people(session: Session, link: LinkedTrip, trip: Trip, sent: list[dict]) -> dict[str, int]:
    """{the host's reference: local traveller}, with the copy's roster made to match.
    Whoever the link was made for is the person's own traveller; everyone else is a name
    that belongs to this link alone (scope.own_people)."""
    from app.trips import who
    me = session.get(User, link.user_id)
    mine = session.get(TravelerIdentity, me.traveler_id) if me and me.traveler_id else None
    here = {t.id: t for t in session.query(TravelerIdentity).filter(
        TravelerIdentity.link_id == link.id)}
    known = _origins(session, link, "person", [str(i) for i in here])
    # A person's reference is made for one link (app/link_payload.py), so one that is
    # known from another trip is a host mixing them up, and nothing of it is written.
    if session.query(Origin.origin_id).filter(
            Origin.user_id == link.user_id, Origin.via == VIA,
            Origin.server_id == link.host_server_id, Origin.kind == "person",
            Origin.origin_id.in_([p["ref"] for p in sent if p["ref"] not in known])).first():
        raise HostError(link_client.BAD_ANSWER)
    out, roles, new, link.you = {}, {}, [], None
    for p in sent:
        if p["is_you"] and mine is not None:
            out[p["ref"]], link.you = mine.id, p["ref"]
            roles[mine.id] = who.roster_role(mine)
            continue
        row = here.get(int(known[p["ref"]].local_id)) if p["ref"] in known else None
        if row is None:
            row = TravelerIdentity(display_name=p["name"], kind="guest", generic=True,
                                   owner_id=link.user_id, link_id=link.id)
            new.append((p["ref"], row))
            continue
        _set(row, display_name=p["name"])
        out[p["ref"]] = row.id
        roles[row.id] = "companion"
    session.add_all(row for _, row in new)
    session.flush()                      # their ids
    for ref, row in new:
        session.add(_origin(link, "person", ref, row.id))
        out[ref] = row.id
        roles[row.id] = "companion"
    on = {r.traveler_id: r for r in session.query(TripTraveler).filter(
        TripTraveler.trip_id == trip.id)}
    for tid, role in roles.items():
        if tid not in on:
            session.add(TripTraveler(trip_id=trip.id, traveler_id=tid, role=role))
    gone = set(on) - set(roles)
    if gone:
        session.query(TripTraveler).filter(TripTraveler.trip_id == trip.id,
                                           TripTraveler.traveler_id.in_(gone)).delete(
            synchronize_session=False)
    _forget_people(session, link.user_id, set(here) - set(roles))
    return out


def _forget_people(session: Session, user_id: str, ids) -> None:
    """Delete these people, who only a linked trip knew."""
    ids = set(ids)
    if not ids:
        return
    session.query(TripActivityTraveler).filter(
        TripActivityTraveler.traveler_id.in_(ids)).delete(synchronize_session=False)
    session.query(Origin).filter(
        Origin.user_id == user_id, Origin.via == VIA, Origin.kind == "person",
        Origin.local_id.in_([str(i) for i in ids])).delete(synchronize_session=False)
    session.query(TravelerIdentity).filter(
        TravelerIdentity.id.in_(ids), TravelerIdentity.link_id.isnot(None)).delete(
        synchronize_session=False)


def _timeline(session: Session, link: LinkedTrip, trip: Trip, sent: list[dict],
              people: dict[str, int]) -> bool:
    """Make the copy's items the host's, in place. False when some were left out because
    their reference belongs to another trip this person has from the same host."""
    here = {a.id: a for a in session.query(TripActivity).filter(
        TripActivity.trip_id == trip.id).populate_existing()}
    known = _origins(session, link, "activity", list(here))
    new = [i["ref"] for i in sent if i["ref"] not in known]
    elsewhere = {row[0] for row in session.query(Origin.origin_id).filter(
        Origin.user_id == link.user_id, Origin.via == VIA,
        Origin.server_id == link.host_server_id, Origin.kind == "activity",
        Origin.origin_id.in_(new))} if new else set()
    tagged: dict[str, set[int]] = {}
    for aid, tid in session.query(
            TripActivityTraveler.activity_id, TripActivityTraveler.traveler_id).filter(
            TripActivityTraveler.activity_id.in_(list(here))):
        tagged.setdefault(aid, set()).add(tid)

    from app.trips import who
    # Written in a few statements, however many rows: SQLite has one writer, and everyone
    # else's changes wait for this one.
    now, keep, fresh, everyone = _now(), set(), [], set(people.values())
    origins, retagged, tags = [], [], []
    for item in sent:
        if item["ref"] in elsewhere:
            continue
        values = {"type": item["type"], "starts_at": item["values"].get("when", ""),
                  "values": item["values"], "geo": item["geo"],
                  "cancel_reason": item["cancel_reason"] if item["cancelled"] else None}
        proposed = item.get("proposed") or {}
        by = who.author(people[proposed["by"]] if proposed["by"] else None) if (
            proposed and not proposed["suggested"]) else None
        values |= {"proposed_start": proposed.get("start"), "proposed_end": proposed.get("end"),
                   "proposed_by": by}
        if item["ref"] in known:
            aid = known[item["ref"]].local_id
            row = here[aid]
            _set(known[item["ref"]], version=item.get("version"))
            _set(row, **values, proposed_at=(row.proposed_at or now) if proposed else None,
                 cancelled_at=(row.cancelled_at or now) if item["cancelled"] else None)
        else:
            aid = str(uuid.uuid4())
            # Not session.add: a new item's insert hook would give a hotel a proposed
            # time (D-252) that nobody on the host proposed.
            fresh.append({"id": aid, "trip_id": trip.id, **values,
                          "proposed_at": now if proposed else None,
                          "cancelled_at": now if item["cancelled"] else None})
            origins.append({"user_id": link.user_id, "via": VIA, "kind": "activity",
                            "server_id": link.host_server_id, "origin_id": item["ref"],
                            "local_id": aid, "version": item.get("version")})
        keep.add(aid)
        want = {people[r] for r in item["for"]}
        want = set() if want == everyone else want
        if want != tagged.get(aid, set()):
            if aid in tagged:
                retagged.append(aid)
            tags += [{"activity_id": aid, "traveler_id": t} for t in want]
    if retagged:
        session.query(TripActivityTraveler).filter(
            TripActivityTraveler.activity_id.in_(retagged)).delete(synchronize_session=False)
    for model, rows in ((TripActivity, fresh), (Origin, origins), (TripActivityTraveler, tags)):
        if rows:
            session.execute(insert(model), rows)
    gone = set(here) - keep
    if gone:
        for model, column in ((TripActivityTraveler, TripActivityTraveler.activity_id),
                              (TripActivity, TripActivity.id)):
            session.query(model).filter(column.in_(gone)).delete(synchronize_session=False)
        session.query(Origin).filter(
            Origin.user_id == link.user_id, Origin.via == VIA, Origin.kind == "activity",
            Origin.local_id.in_(gone)).delete(synchronize_session=False)
    session.flush()
    return not elsewhere


def _costs(link: LinkedTrip, sent: dict | None, people: dict[str, int]) -> dict | None:
    """The host's costs with this copy's people in them (D-298). They stay one document, on
    the link: as rows of their own they would be added up here, from a list that isn't
    everybody's, and counted wherever costs are."""
    if sent is None:
        return None

    def here(row: dict) -> dict:
        return row | {k: people.get(row[k]) for k in ("person", "paid_by", "from", "to")
                      if k in row}
    space = uuid.UUID(link.id)
    return sent | {
        "list": [{**here(c), "id": str(uuid.uuid5(space, c["ref"])),
                  "shares": [here(s) for s in c["shares"]]} for c in sent["list"]],
        "balances": [here(b) for b in sent["balances"]],
        "transfers": [here(t) for t in sent["transfers"]]}


def costs(session: Session, user, trip) -> dict | None:
    """What the host sent of this person's costs. None for a trip of this server's own, and
    where the host sends none."""
    if not scope.edits_through_host(session, user, trip):
        return None
    link = of(session, trip)
    return link.costs if link is not None else None


def _write(session: Session, link: LinkedTrip, doc: dict | None, etag: str | None) -> None:
    """Make the copy what the host sent, or note that nothing changed. The caller holds
    the link (`_hold`) and commits."""
    now, first = _now(), link.trip_id is None
    if doc is not None:
        if doc["server_id"] != link.host_server_id:
            raise _Changed(doc["server_id"])
        trip = _copy(session, link, doc["trip"]["ref"])
        sent = doc["trip"]
        _set(trip, name=sent["name"], start_date=sent["start_date"], end_date=sent["end_date"],
             cancelled_at=(trip.cancelled_at or now) if sent["cancelled"] else None,
             notes=sent.get("notes"), cancel_reason=sent.get("cancel_reason"))
        people = _people(session, link, trip, doc["people"])
        whole = _timeline(session, link, trip, doc["timeline"], people)
        link.costs = _costs(link, doc.get("costs"), people)
        trip.updated_at = now
        link.role, link.name, link.etag = doc["role"], sent["name"], etag if whole else None
        link.editing = doc.get("editing", False)
        from app import trip_themes
        trip_themes.forget(link.user_id)
        if first:
            _event(session, link, "link_accepted")
    else:
        trip = session.get(Trip, link.trip_id)
    link.state, link.last_error, link.failures = OK, None, 0
    link.refreshed_at = link.tried_at = now
    link.next_at, link.seen_server_id = _next(trip, now), None
    _release(link)
    session.flush()


def _store(session: Session, link_id: str, token: str, doc, etag) -> str:
    """`_write` in a transaction of its own, whatever comes of it written down."""
    link = _hold(session, link_id, token)
    if link is None:
        return "skipped"                 # they left meanwhile, or someone else has it now
    try:
        _write(session, link, doc, etag)
        session.commit()
        return "same" if doc is None else "updated"
    except _Changed as ex:
        session.rollback()
        link = _hold(session, link_id, token)
        if link is None:
            return "skipped"
        if link.trip_id is None:         # nothing here yet to protect or to ask about
            return _failed(session, link_id, token, HostError(link_client.BAD_ANSWER))
        link.state, link.seen_server_id, link.next_at = CHANGED, str(ex), None
        link.tried_at = _now()
        _release(link)
        session.commit()
        return "changed"
    except HostError as ex:
        session.rollback()
        return _failed(session, link_id, token, ex)
    except SQLAlchemyError as ex:
        # Not the error itself: a database's message holds the values it was given.
        session.rollback()
        if isinstance(ex, IntegrityError):
            log.info("a linked trip was written twice at once; it is tried again")
        else:
            log.error("a linked trip could not be written (%s)", type(ex).__name__)
        return _failed(session, link_id, token, HostError(link_client.FAILED))


# --------------------------------------------------------------------------- refreshing
def _may_ask(link: LinkedTrip | None, again: bool) -> bool:
    if link is None or not link.credential_ct:
        return False
    if link.state == JOINING:
        return link.host_server_id is not None       # the host took the invitation
    return link.state in (OK, UNREACHABLE) or again and link.state == REFUSED


def refresh(session_factory, link_id: str, *, again: bool = False) -> str:
    """Ask the host and bring the copy up to date: updated, same, ended, refused, changed,
    failed or skipped. Never raises for anything the host does. `again`: the person asks
    for a link the host refused before."""
    if not joining():
        return "skipped"
    with session_factory() as session:
        token = _claim(session, link_id)
        if token is None:
            return "skipped"
        link = session.get(LinkedTrip, link_id)
        credential = _credential(link) if _may_ask(link, again) else None
        if credential is None:
            link = _hold(session, link_id, token)
            if link is not None:
                _release(link)
                session.commit()
            return "skipped"
        host_url, etag, user_id = link.host_url, link.etag, link.user_id
    try:
        with _turn(user_id):
            doc, etag = link_client.fetch(host_url, credential, etag)
    except _NoTurn:
        with session_factory() as session:
            return _failed(session, link_id, token, HostError(link_client.CROWDED))
    except HostError as ex:
        with session_factory() as session:
            return _failed(session, link_id, token, ex)
    with session_factory() as session:
        try:
            return _store(session, link_id, token, doc, etag)
        except AlreadyJoined:            # joined twice, and the first answer came late
            session.rollback()
            _discard(session, link_id, token)
    say_goodbye([(host_url, credential)])
    return "skipped"


def refresh_for(session_factory, user_id: str, link_id: str, *, again: bool = False) -> str:
    """`refresh`, because this person opened the trip or pressed "Try again". Refused when
    they did that a lot."""
    _count(refresh_limiter, user_id)
    return refresh(session_factory, link_id, again=again)


def stale(link: LinkedTrip | None) -> bool:
    """Should opening the trip ask the host (§6.3)?"""
    if link is None or not joining() or link.state not in (OK, UNREACHABLE):
        return False
    now = _now()
    if (link.last_error in (link_client.BUSY, link_client.LATER)
            and link.next_at and _aware(link.next_at) > now):
        return False                     # it said when to come back
    return link.tried_at is None or _aware(link.tried_at) <= now - FRESH


# --------------------------------------------------------------------------- joining
OWN_SERVER = "That trip is on this server. Open it here, or ask whoever invited you to share " \
             "it with your account."
NOT_USABLE = "This invitation can't be used. It may have been used already, cancelled or run " \
             "out. Ask for a new one."
TOO_MANY = "You've asked other servers a lot in a short time. Wait ten minutes and try again."
TRY_AGAIN = "That didn't work. Try the invitation again."
BUSY_HERE = "Two of your trips are waiting for another server already. Try again in a moment."

_SAYS = {
    link_client.PAUSED: NOT_USABLE,
    link_client.BUSY: "{host} is getting too many requests. Try again in ten minutes.",
    link_client.CROWDED: "This server is busy with other trips. Try again in a moment.",
    link_client.NEWER: "{host} runs a different version of Run·dere than this server can "
                       "read. One of the two needs an update.",
    link_client.BLOCKED: "This server doesn't connect to {host}. An address on a home network "
                         "works only if an admin allows it (TX_INTEGRATION_ALLOWED_HOSTS).",
    link_client.CERTIFICATE: "This server doesn't trust {host}'s certificate, so nothing was "
                             "sent there.",
    link_client.TOO_LARGE: "That trip is too large to join.",
    link_client.BAD_ANSWER: "{host} answered, but not as a Run·dere server does.",
    link_client.REDIRECT: "{host} answered, but not as a Run·dere server does.",
}


def says(code: str, host_url: str) -> str:
    return _SAYS.get(code, "{host} isn't answering. Try again later.").format(
        host=link_client.host_name(host_url))


def _own_address() -> str | None:
    try:
        parts = link_client.urlsplit(settings.public_base_url.strip().lower())
        return parts.netloc or None
    except ValueError:
        return None


def parse(typed: str) -> tuple[str, str]:
    found = link_client.parse_invitation(typed)
    if found is None:
        raise Refused("That doesn't look like an invitation. Paste the whole link, from "
                      "https:// to the end.")
    if link_client.host_name(found[0]) == _own_address():
        raise Refused(OWN_SERVER)
    return found


def _check_host(session: Session, user_id: str, server_id: str, host_url: str) -> None:
    """A server says its own id, so it could say another's. One this person already has
    trips from is known by its address too."""
    if server_id == server_identity.server_id(session):
        raise Refused(OWN_SERVER)
    known = session.query(LinkedTrip.host_url).filter(
        LinkedTrip.user_id == user_id, LinkedTrip.host_server_id == server_id,
        LinkedTrip.state != ENDED, LinkedTrip.host_url != host_url).first()
    if known:
        raise Refused(f"{link_client.host_name(host_url)} says it is the server you know as "
                      f"{link_client.host_name(known[0])}. If its address changed, leave the "
                      "trips you have from there first.")


def preview(session_factory, user_id: str, typed: str) -> tuple[str, link_client.Invitation]:
    """(the host's address, what the invitation is for). Changes nothing on either side."""
    host_url, code = parse(typed)
    _count(ask_limiter, user_id)
    try:
        with _turn(user_id):
            found = link_client.preview(host_url, code)
    except HostError as ex:
        raise Refused(says(ex.code, host_url)) from None
    with session_factory() as session:
        _check_host(session, user_id, found.server_id, host_url)
    return host_url, found


def introduces(session: Session, user) -> tuple[str | None, str | None]:
    """(the person's name as a traveller, this server's address): what the host's owner is
    told about who joined (§3). Never a username. The page says so before they join."""
    me = session.get(TravelerIdentity, user.traveler_id) if user.traveler_id else None
    own = _own_address()
    return (me.display_name if me is not None else None,
            own if own and link_client.re.fullmatch(r"[a-z0-9.-]+(:[0-9]{1,5})?", own) else None)


def _start(session: Session, user_id: str, host_url: str, code: str) -> tuple[str, bool]:
    """(the id of this invitation's link, whether it is new). Its credential is stored
    before the host hears it, so a lost answer or a second click finds the same one."""
    invite_hash = digest(f"{host_url}#{code}")

    def known():
        return session.query(LinkedTrip.id).filter_by(user_id=user_id,
                                                      invite_hash=invite_hash).scalar()
    if not lock_account(session, user_id):       # deleted meanwhile: nothing is left behind
        session.rollback()
        raise Refused(TRY_AGAIN)
    link_id = known()
    if link_id is not None:
        session.rollback()
        return link_id, False
    if session.query(LinkedTrip).filter(LinkedTrip.user_id == user_id,
                                        LinkedTrip.state != ENDED).count() >= MAX_PER_PERSON:
        raise Refused(f"You can join {MAX_PER_PERSON} trips on other servers at most.")
    link = LinkedTrip(id=str(uuid.uuid4()), user_id=user_id, host_url=host_url,
                      invite_hash=invite_hash, state=JOINING)
    link.credential_ct = secretbox.encrypt(secrets.token_urlsafe(32), _aad(link))
    session.add(link)
    try:
        session.commit()
    except IntegrityError:               # the other half of a double click
        session.rollback()
        return known() or _start(session, user_id, host_url, code)[0], False
    return link.id, True


def _wait(session_factory, link_id: str) -> str | None:
    """What came of a Join somebody else has in hand (the first of two clicks)."""
    until = time.monotonic() + link_client.DEADLINE
    while time.monotonic() < until:
        with session_factory() as session:
            link = session.get(LinkedTrip, link_id)
            if link is None or link.trip_id or link.claim is None:
                return link.trip_id if link is not None else None
        time.sleep(0.25)
    return None


@dataclass(frozen=True)
class Joined:
    trip_id: str
    already: bool = False


def join(session_factory, user_id: str, typed: str) -> Joined:
    """Use an invitation and make the copy. Safe to repeat with the same invitation: after
    a lost answer it goes on where it stopped, and once joined it finds the trip."""
    host_url, code = parse(typed)
    _count(ask_limiter, user_id)
    with session_factory() as session:
        user = session.get(User, user_id)
        if user is None:
            raise Refused(TRY_AGAIN)
        name, server = introduces(session, user)
        link_id, new = _start(session, user_id, host_url, code)
        link = session.get(LinkedTrip, link_id)
        if link is not None and link.trip_id:
            return Joined(link.trip_id, already=True)
        token = _claim(session, link_id)
        credential = _credential(link) if link is not None else None
    if token is None:
        trip_id = _wait(session_factory, link_id)
        if trip_id is None:
            raise Refused(TRY_AGAIN)
        return Joined(trip_id)
    if credential is None:
        with session_factory() as session:
            _discard(session, link_id, token)
        raise Refused(TRY_AGAIN)

    try:
        with _turn(user_id):
            doc, etag = _accept(session_factory, user_id, link_id, token, host_url, code,
                                credential, new=new, name=name, server=server)
    except _NoTurn:
        with session_factory() as session:       # nobody was asked
            if new:
                _discard(session, link_id, token)
            elif (link := _hold(session, link_id, token)) is not None:
                _release(link)
                session.commit()
        raise
    return _finish(session_factory, link_id, token, host_url, credential, doc, etag)


def _accept(session_factory, user_id: str, link_id: str, token: str, host_url: str, code: str,
            credential: str, *, new: bool, name: str | None, server: str | None):
    """Trade the invitation for the trip: (the trip, its ETag), or Refused."""
    sent = not new
    try:
        if new:
            # Before the code is used up: is this a server to join from at all?
            found = link_client.preview(host_url, code)
            with session_factory() as session:
                _check_host(session, user_id, found.server_id, host_url)
        sent = True
        try:
            found = link_client.join(host_url, code, credential, name=name, server=server,
                                     server_id=server_identity.server_id())
            server_id, trip_name, role = found.server_id, found.trip_name, found.role
        except HostError as ex:
            # An older attempt may have been taken, and the code run out since.
            if new or ex.code != link_client.PAUSED:
                raise
            server_id = trip_name = role = None
        doc, etag = None, None
        if server_id is None:
            doc, etag = link_client.fetch(host_url, credential)
            server_id, trip_name, role = doc["server_id"], doc["trip"]["name"], doc["role"]
        with session_factory() as session:
            _check_host(session, user_id, server_id, host_url)
            link = _hold(session, link_id, token)
            if link is None:
                raise Refused(TRY_AGAIN)
            link.host_server_id, link.name, link.role = server_id, trip_name, role
            session.commit()
        if doc is None:
            doc, etag = link_client.fetch(host_url, credential)
    except Refused:
        _give_up(session_factory, link_id, token, host_url, credential if sent else None)
        raise
    except HostError as ex:
        _not_joined(session_factory, link_id, token, host_url, ex, sent)
    return doc, etag


def _give_up(session_factory, link_id, token, host_url, credential) -> None:
    with session_factory() as session:
        _discard(session, link_id, token)
    if credential is not None:
        say_goodbye([(host_url, credential)])


def _not_joined(session_factory, link_id, token, host_url, ex: HostError, sent: bool) -> NoReturn:
    """The host gave no trip. Whether the row stays depends on whether the host may have
    taken the invitation: if so, only this credential opens it now."""
    with session_factory() as session:
        link = _hold(session, link_id, token)
        if link is None:
            raise Refused(says(ex.code, host_url))
        final = ex.code in (link_client.PAUSED, link_client.ENDED, link_client.UNKNOWN)
        if link.host_server_id is None and (not sent or final):
            session.query(LinkedTrip).filter(LinkedTrip.id == link_id).delete(
                synchronize_session=False)
            session.commit()
            raise Refused(NOT_USABLE if final else says(ex.code, host_url))
        if ex.code == link_client.ENDED:             # accepted, and over before it arrived
            session.delete(link)
            session.commit()
            raise Refused("Whoever invited you has stopped sharing this trip, so there is "
                          "nothing to join. Ask them for a new invitation.")
        accepted = link.host_server_id is not None
        session.commit()
        _failed(session, link_id, token, ex)
    if accepted:
        raise Refused("Your invitation was accepted, but the trip hasn't arrived yet. It will "
                      "appear here by itself, or use the invitation again in a while.")
    raise Refused(says(ex.code, host_url) + " Your invitation is still good: use the same "
                  "link again.")


def _finish(session_factory, link_id, token, host_url, credential, doc, etag) -> Joined:
    for attempt in (1, 2):
        with session_factory() as session:
            try:
                came = _store(session, link_id, token, doc, etag)
                link = session.get(LinkedTrip, link_id, populate_existing=True)
                if came == "updated" and link is not None and link.trip_id:
                    return Joined(link.trip_id)
                raise Refused("Your invitation was accepted, but the trip couldn't be read. "
                              "Try the invitation again in a while.")
            except AlreadyJoined as ex:
                session.rollback()
                trip_id = ex.trip_id
                other = session.query(LinkedTrip.id).filter_by(trip_id=trip_id).scalar()
        # They have it. Does that link still work? If the owner removed it and invited
        # them again, this one takes its place.
        if attempt == 2 or other is None or refresh(session_factory, other) not in (
                "ended", "refused"):
            break
    _give_up(session_factory, link_id, token, host_url, credential)
    return Joined(trip_id, already=True)


# --------------------------------------------------------------------------- leaving
def forget_copy(session: Session, trip: Trip, link_id: str | None = None) -> None:
    """The rows only a linked trip has. Called by `purge_trip` for the rest of it."""
    link_ids = {link_id} if link_id else {row[0] for row in session.query(LinkedTrip.id).filter(
        LinkedTrip.trip_id == trip.id)}
    acts = [row[0] for row in session.query(TripActivity.id).filter(
        TripActivity.trip_id == trip.id)]
    session.query(Origin).filter(
        Origin.user_id == trip.owner_id, Origin.via == VIA, Origin.kind.in_(("trip", "activity")),
        Origin.local_id.in_([trip.id, *acts])).delete(synchronize_session=False)
    roster = session.query(TripTraveler.traveler_id).filter(TripTraveler.trip_id == trip.id)
    _forget_people(session, trip.owner_id, {row[0] for row in session.query(
        TravelerIdentity.id).filter(TravelerIdentity.link_id.isnot(None), or_(
            TravelerIdentity.link_id.in_(link_ids), TravelerIdentity.id.in_(roster)))})
    session.query(LinkedTrip).filter(LinkedTrip.trip_id == trip.id).delete(
        synchronize_session=False)


def orphans(session: Session, live, *, execute: bool) -> int:
    """`purge_orphans` for links whose copy is gone (app/trips/purge.py)."""
    lost = session.query(LinkedTrip).filter(LinkedTrip.trip_id.isnot(None),
                                            ~LinkedTrip.trip_id.in_(live))
    n = lost.count()
    if execute and n:
        for link in lost.all():
            _forget_people(session, link.user_id, {row[0] for row in session.query(
                TravelerIdentity.id).filter(TravelerIdentity.link_id == link.id)})
            session.delete(link)
        session.flush()
    return n


def leave(session: Session, trip: Trip) -> None:
    """The person leaves: the copy, the people who came with it and the credential go now,
    and the host is told afterwards. Their journal entries stay (house rule 3)."""
    from app.trips.purge import purge_trip
    trip_id = trip.id
    session.rollback()
    # Take the row from a refresh in progress, or wait for the one that is writing.
    session.query(LinkedTrip).filter(LinkedTrip.trip_id == trip_id).update(
        {"claim": None, "claim_until": None}, synchronize_session=False)
    trip = session.get(Trip, trip_id, populate_existing=True)
    if trip is None:
        return
    link = session.query(LinkedTrip).filter_by(trip_id=trip_id).one_or_none()
    credential = _credential(link) if link is not None else None
    host_url = link.host_url if link is not None else None
    if link is not None:
        _event(session, link, "link_departed")
        session.flush()
    purge_trip(session, trip)
    session.commit()
    if credential is not None:
        say_goodbye([(host_url, credential)])


def lock_account(session: Session, user_id: str) -> bool:
    """Hold the account until the caller commits, so that a trip isn't joined while its
    deletion runs. False when it is gone. An UPDATE that changes nothing, as in
    `trip_links.lock`."""
    return bool(session.execute(text("UPDATE users SET id = id WHERE id = :id"),
                                {"id": user_id}).rowcount)


def let_go(session: Session, user_id: str) -> None:
    """Before an account is deleted: take its links from whatever is refreshing or joining,
    or wait for the one that is writing. Before any other row of a copy, in the order a
    refresh takes them, or the two could wait for each other. What they were doing finds
    its claim gone and writes nothing."""
    lock_account(session, user_id)
    session.query(LinkedTrip).filter(LinkedTrip.user_id == user_id).update(
        {"claim": None, "claim_until": None}, synchronize_session=False)


def farewells(session: Session, user_id: str) -> list[tuple[str, str]]:
    """The hosts to tell when this account is deleted, each with its credential."""
    out = []
    for link in session.query(LinkedTrip).filter(LinkedTrip.user_id == user_id):
        credential = _credential(link)
        if credential is not None:
            out.append((link.host_url, credential))
    return out


def _tell(host_url: str, credentials: list[str]) -> None:
    for credential in credentials:
        try:
            link_client.leave(host_url, credential)
        except HostError as ex:
            # Once is all: the credential is gone from here, and the owner can remove the
            # link. A host that is away is away for the rest of them too.
            log.info("a host wasn't told that someone left (%s)", ex.code)
            if ex.code in (link_client.TIMEOUT, link_client.UNREACHABLE):
                break


def say_goodbye(told: list[tuple[str, str]]) -> None:
    hosts: dict[str, list[str]] = {}
    for host_url, credential in told:
        hosts.setdefault(host_url, []).append(credential)
    for host_url, credentials in hosts.items():
        _submit(_tell, host_url, credentials)


# --------------------------------------------------------------------------- the person's say
def notices(session: Session, user) -> list[dict]:
    """What the Trips page tells them: trips that ended, and ones still on their way."""
    if user is None:
        return []
    return [{"id": r.id, "name": r.name or "A trip", "host": link_client.host_name(r.host_url),
             "ended": r.state == ENDED, "arrived": r.refreshed_at is not None,
             "planned": r.role == "traveller"}
            for r in session.query(LinkedTrip).filter(
                LinkedTrip.user_id == user.id, LinkedTrip.trip_id.is_(None),
                or_(LinkedTrip.state == ENDED, LinkedTrip.host_server_id.isnot(None)))
            .order_by(LinkedTrip.created_at, LinkedTrip.id)]


def dismiss(session: Session, user, link_id: str) -> bool:
    n = session.query(LinkedTrip).filter(
        LinkedTrip.id == link_id, LinkedTrip.user_id == user.id,
        LinkedTrip.state == ENDED).delete(synchronize_session=False)
    session.commit()
    return bool(n)


def of(session: Session, trip) -> LinkedTrip | None:
    return (session.query(LinkedTrip).filter_by(trip_id=trip.id).one_or_none()
            if scope.is_linked(trip) else None)


def for_trips(session: Session, trips) -> dict[str, LinkedTrip]:
    """{trip id: its link}, for a list."""
    ids = [t.id for t in trips if scope.is_linked(t)]
    return ({r.trip_id: r for r in session.query(LinkedTrip).filter(LinkedTrip.trip_id.in_(ids))}
            if ids else {})


def _ago(then: datetime | None) -> str:
    if then is None:
        return "never"
    minutes = max(0, int((_now() - _aware(then)).total_seconds() // 60))
    for size, word in ((1440, "day"), (60, "hour"), (1, "minute")):
        if minutes >= size:
            n = minutes // size
            return f"{n} {word}{'' if n == 1 else 's'} ago"
    return "just now"


def view(session: Session, trip) -> dict | None:
    """What a page says about a linked trip, or None for one of this server's own."""
    if not scope.is_linked(trip):
        return None
    link = of(session, trip)
    if link is None:                     # half a copy: it can still be left
        return {"host": "another server", "state": OK, "updated": "never", "note": None,
                "stale": False, "retry": False, "seen": None}
    host = link_client.host_name(link.host_url)
    note = {
        UNREACHABLE: says(link.last_error or "", link.host_url)
        if link.last_error in (link_client.BLOCKED, link_client.CERTIFICATE, link_client.NEWER)
        else f"{host} isn't answering.",
        REFUSED: f"{host} doesn't recognise your link any more, so this copy no longer updates. "
                 "Ask whoever shared the trip to invite you again.",
        CHANGED: f"A different Run·dere server answers at {host} now, so updating has stopped. "
                 "Continue only if whoever shared the trip says it moved or was set up again.",
    }.get(link.state)
    if note is None and not joining():
        note = "Updating trips from other servers is turned off here."
    return {"host": host, "state": link.state, "updated": _ago(link.refreshed_at), "note": note,
            "stale": stale(link), "retry": joining() and link.state in (REFUSED, UNREACHABLE),
            "seen": link.seen_server_id if link.state == CHANGED else None}


def whose(session: Session, trip) -> str:
    """What the apps' Sharing says for a linked trip's owner (SPEC-14 §6.2). The copy's
    `owner_id` is the person who joined, never the owner. The host doesn't send the owner's
    name (§4), so this says where they are and no more."""
    link = of(session, trip)
    return f"Someone on {link_client.host_name(link.host_url) if link else 'another server'}"


def confirm(session: Session, trip, server_id: str) -> None:
    """The person says the other server at this address is right (§6.3). `server_id` is the
    one the page showed; a third one since then isn't it."""
    trip_id = trip.id
    session.rollback()
    session.query(LinkedTrip).filter(LinkedTrip.trip_id == trip_id).update(
        {"claim": None, "claim_until": None}, synchronize_session=False)
    link = session.query(LinkedTrip).filter_by(trip_id=trip_id).populate_existing().one_or_none()
    if link is None or link.state != CHANGED or link.seen_server_id != server_id:
        session.rollback()
        return
    _check_host(session, link.user_id, server_id, link.host_url)
    acts = session.query(TripActivity.id).filter(TripActivity.trip_id == trip_id)
    people = [str(row[0]) for row in session.query(TravelerIdentity.id).filter(
        TravelerIdentity.link_id == link.id)]
    try:
        session.query(Origin).filter(
            Origin.user_id == link.user_id, Origin.via == VIA,
            Origin.server_id == link.host_server_id,
            or_(Origin.local_id == trip_id, Origin.local_id.in_(acts),
                (Origin.kind == "person") & Origin.local_id.in_(people))).update(
            {"server_id": server_id}, synchronize_session=False)
        link.host_server_id, link.seen_server_id, link.etag = server_id, None, None
        link.state, link.tried_at, link.next_at = OK, None, _now()
        session.commit()
    except IntegrityError:
        session.rollback()
        raise Refused("You already have a trip from that server that this one would "
                      "replace. Leave this trip instead.") from None


# --------------------------------------------------------------------------- in the background
# Three pools: what people set off (an app opening a trip) never waits for the round, nor
# the round for them. Goodbyes, which nobody waits for, go one at a time: someone leaving a
# lot of slow hosts holds up other goodbyes and never a join (D-293).
_pools: dict[str, ThreadPoolExecutor] = {}
_pool_lock = threading.Lock()
_queued: set[str] = set()
_stop = threading.Event()
_thread: threading.Thread | None = None
EVERY = 60
HOST_SECONDS = 60                        # of one round, for one host's trips
_in_hand: set[str] = set()               # hosts an earlier round is still asking


def _pool(name: str, at_once: int = 4) -> ThreadPoolExecutor:
    with _pool_lock:
        if name not in _pools:
            _pools[name] = ThreadPoolExecutor(max_workers=at_once, thread_name_prefix=name)
        return _pools[name]


def _submit(fn, *args) -> None:
    """Away from any request: four at a time, and goodbyes one."""
    pool = _pool("links-goodbye", 1) if fn is _tell else _pool("links")
    pool.submit(fn, *args)


def _submit_round(fn, *args) -> None:
    _pool("links-round").submit(fn, *args)


def refresh_soon(session_factory, link_id: str, user_id: str) -> None:
    """For an app or agent that opened the trip: it gets the copy as it is, and the next
    time it asks, what the host said."""
    with _pool_lock:
        if link_id in _queued or len(_queued) >= 200:
            return
        _queued.add(link_id)

    def run():
        try:
            refresh_for(session_factory, user_id, link_id)
        except Refused:
            pass                         # they opened a lot of them: the next round has it
        except Exception as ex:
            log.error("a linked trip's refresh failed (%s)", type(ex).__name__)
        finally:
            with _pool_lock:
                _queued.discard(link_id)
    _submit(run)


def _one_host(session_factory, host_url: str, link_ids: list[str]) -> None:
    """One link after the other. After a failure or a minute the rest wait for the next
    round, so a host that is down or slow costs little of it, however many trips it has
    here."""
    until = time.monotonic() + HOST_SECONDS
    try:
        for link_id in link_ids:
            if (refresh(session_factory, link_id) == "failed" or _stop.is_set()
                    or time.monotonic() > until):
                break
    except Exception as ex:
        log.error("a linked trip's refresh failed (%s)", type(ex).__name__)
    finally:
        with _pool_lock:
            _in_hand.discard(host_url)


def run_due(session_factory) -> int:
    """Refresh the copies whose time has come, of people who can use them. Returns how
    many hosts are asked. It waits for none of them: the next round leaves out a host
    that this one still has in hand, and goes on with the others."""
    if not joining():
        return 0
    with session_factory() as session:
        due = session.query(LinkedTrip.id, LinkedTrip.host_url).join(
            User, User.id == LinkedTrip.user_id).filter(
            LinkedTrip.next_at <= _now(), scope.usable_account(),
            or_(LinkedTrip.state.in_((OK, UNREACHABLE)),
                (LinkedTrip.state == JOINING) & LinkedTrip.host_server_id.isnot(None))
        ).order_by(LinkedTrip.next_at).limit(500).all()
    hosts: dict[str, list[str]] = {}
    for link_id, host_url in due:
        hosts.setdefault(host_url, []).append(link_id)
    with _pool_lock:
        hosts = {url: ids for url, ids in hosts.items() if url not in _in_hand}
        _in_hand.update(hosts)
    for host_url, ids in hosts.items():
        _submit_round(_one_host, session_factory, host_url, ids)
    return len(hosts)


def tidy(session: Session) -> None:
    """Daily: news nobody closed, and invitations that came to nothing."""
    now, told = _now(), []
    session.query(LinkedTrip).filter(
        LinkedTrip.state == ENDED, LinkedTrip.tried_at < now - timedelta(days=NOTICE_DAYS)).delete(
        synchronize_session=False)
    for link in session.query(LinkedTrip).filter(
            LinkedTrip.state == JOINING, LinkedTrip.trip_id.is_(None),
            LinkedTrip.created_at < now - timedelta(days=JOIN_DAYS)):
        credential = _credential(link)
        if credential is not None:
            told.append((link.host_url, credential))
        session.delete(link)
    session.commit()
    say_goodbye(told)


def _loop(session_factory) -> None:
    while not _stop.wait(EVERY):
        try:
            run_due(session_factory)
        except Exception as ex:
            log.error("the linked-trip round failed (%s); trying again", type(ex).__name__)


def start(session_factory) -> bool:
    """Start refreshing in the background, once per process, when joining is on. Two
    processes do no harm: a link is claimed before its host is asked."""
    global _thread
    if not joining() or (_thread is not None and _thread.is_alive()):
        return False
    _stop.clear()
    _thread = threading.Thread(target=_loop, args=(session_factory,), name="linked-trips",
                               daemon=True)
    _thread.start()
    return True


def stop() -> None:
    _stop.set()
    with _pool_lock:
        pools = list(_pools.values())
        _pools.clear()
        _queued.clear()
        _in_hand.clear()
    for pool in pools:
        pool.shutdown(wait=False, cancel_futures=True)
