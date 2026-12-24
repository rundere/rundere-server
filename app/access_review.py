"""Run·dere — who and what can reach a person's trips (SPEC-17 §3.2, D-287).

What was given away with only a password shouldn't outlive the person's second
step unasked. So this lists everything that still opens their trips: people on
this server, people on others, API tokens and connected apps. It is shown once
after a second step is set up, and is under Account at any time.

Looking changes nothing. Shares, tokens and apps keep working meanwhile, so that
turning a second step on doesn't cut a family off. Only links to other servers
made without one pause until the person says (app/trip_links.py, D-290).
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import or_

from app.models import (Household, HouseholdMember, OAuthGrant, PersonalApiToken, Trip,
                        TripMember, TripTraveler, User, UserMfa)

PATH = "/account/access"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _trips(session, user) -> dict[str, Trip]:
    # Only their own, also for an admin: narrower than `scope.trip_filter`.
    return {t.id: t for t in session.query(Trip).filter(Trip.owner_id == user.id)}


def items(session, user) -> list[dict]:
    """{key, kind, title, about, at, …} for each, in the order shown. `key` names
    it in the page's form; `without`: a second step wasn't passed when it was made."""
    from app import oauth, trip_links, trip_sharing
    trips = _trips(session, user)
    out: list[dict] = []

    def add(kind, id_, title, about, at=None, **more):
        out.append({"key": f"{kind}:{id_}", "kind": kind, "title": title, "about": about,
                    "at": at, "without": False, "paused": False, **more})
    by_name = sorted(trips.values(), key=lambda t: (t.name or "", t.id))
    for trip in by_name:
        for t, who in (session.query(TripTraveler, User)
                       .join(User, User.traveler_id == TripTraveler.traveler_id)
                       .filter(TripTraveler.trip_id == trip.id, User.id != user.id,
                               TripTraveler.awaiting_owner.is_(False))    # SPEC-16 §6: not yet
                       .order_by(User.username)):
            add("roster", f"{trip.id}:{t.traveler_id}", who.username,
                f"travels on “{trip.name}”: can see and edit it")
        for member, who in (session.query(TripMember, User)
                            .join(User, User.id == TripMember.user_id)
                            .filter(TripMember.trip_id == trip.id).order_by(User.username)):
            add("share", member.id, who.username, f"can view “{trip.name}”", member.created_at)
        for r in trip_sharing.waiting(session, trip):
            add("request", r.id, r.typed, f"asked to view “{trip.name}”, not answered yet",
                r.created_at)
    for link, trip in trip_links.reviewable(session, user):
        add("link", link.id, link.name,
            (f"on another server{f' ({link.guest_server})' if link.guest_server else ''}, sees "
             if link.joined_at else "invited from another server to see ") + f"“{trip.name}”",
            link.created_at, without=link.made_with != trip_links.STEP,
            paused=link.joined_at is not None and trip_links.paused(session, link, trip))
    for t in (session.query(PersonalApiToken)
              .filter(PersonalApiToken.user_id == user.id, PersonalApiToken.revoked_at.is_(None),
                      PersonalApiToken.token_version == user.token_version,
                      or_(PersonalApiToken.expires_at.is_(None),
                          PersonalApiToken.expires_at > _now()))
              .order_by(PersonalApiToken.created_at)):
        add("token", t.id, t.name, "API token: acts as you", t.created_at, without=not t.mfa)
    for g in (session.query(OAuthGrant)
              .filter(OAuthGrant.user_id == user.id, OAuthGrant.revoked_at.is_(None),
                      OAuthGrant.token_version == user.token_version,
                      OAuthGrant.expires_at > _now()).order_by(OAuthGrant.created_at)):
        add("app", g.id, oauth.client_name(session, g.client_id), "connected app: acts as you",
            g.created_at, without=not g.mfa)
    return out


def household(session, user) -> dict | None:
    """For information: being in a household opens no trip by itself (D-280)."""
    me = session.get(HouseholdMember, user.id)
    home = session.get(Household, me.household_id) if me is not None else None
    if home is None:
        return None
    return {"name": home.name, "people": [n for (n,) in session.query(User.username).join(
        HouseholdMember, HouseholdMember.user_id == User.id).filter(
            HouseholdMember.household_id == home.id, User.id != user.id).order_by(User.username)]}


def seen(rows: list[dict]) -> str:
    """What was on the page, so that "This is all right" covers nothing else."""
    from app import authn
    return authn.digest("access", sorted([r["key"], r["title"], r["paused"]] for r in rows))


def due(session, user) -> bool:
    """Is there something for this person to look at? Asked of everyone on Home."""
    from app import trip_links
    if getattr(user, "id", None) is None:
        return False
    waiting = session.query(UserMfa.id).filter(
        UserMfa.user_id == user.id, UserMfa.confirmed_at.isnot(None), UserMfa.proven.is_(True),
        UserMfa.reviewed_at.is_(None)).first() is not None
    return waiting or any(link.joined_at is not None and trip_links.paused(session, link, trip)
                          for link, trip in trip_links.reviewable(session, user))


def step_proven(session, user) -> None:
    """The person's second step shows it's them from now on. In the caller's
    transaction, so nothing made in between is missed."""
    from app import trip_links
    row = (session.query(UserMfa).filter_by(user_id=user.id).populate_existing().one_or_none())
    if row is None or not row.proven or row.confirmed_at is None or row.reviewed_at is not None:
        return
    trip_links.step_proven(session, user)
    if not items(session, user):
        row.reviewed_at = _now()                    # nothing to ask about
    session.flush()


def remove(session, user, key: str) -> bool:
    """Take one thing away. False when it isn't this person's, or is gone."""
    from app import oauth, trip_links, trip_sharing
    from app.trips import who
    if key not in {r["key"] for r in items(session, user)}:
        return False
    kind, _, id_ = key.partition(":")
    if kind == "roster":
        trip_id, _, traveler_id = id_.partition(":")
        who.remove_from_roster(session, trip_id, int(traveler_id))
        session.commit()
    elif kind == "share":
        session.query(TripMember).filter_by(id=id_).delete(synchronize_session=False)
        session.commit()
    elif kind == "request":
        for trip in _trips(session, user).values():
            trip_sharing.cancel(session, trip, id_)
    elif kind == "link":
        for link, trip in trip_links.reviewable(session, user):
            if link.id == id_:
                trip_links.remove(session, user, trip, id_)
                break
    elif kind == "token":
        oauth.revoke_pat(session, user, id_)
    elif kind == "app":
        oauth.revoke_grant(session, session.get(OAuthGrant, id_), actor_id=user.id)
    return True


def finish(session, user, *, shown: str, end_tokens: list[str]) -> bool:
    """"This is all right": end the ticked tokens, let paused links go on, and
    stop asking. False when the list changed since. The caller has checked that
    the session shows it's them (`second_step.proven_session`)."""
    from app import oauth, second_step, trip_links
    second_step.lock(session, user)
    rows = items(session, user)
    if shown != seen(rows):
        session.rollback()
        return False
    trip_links.keep(session, [r["key"].partition(":")[2] for r in rows if r["kind"] == "link"])
    session.query(UserMfa).filter(UserMfa.user_id == user.id, UserMfa.proven.is_(True)).update(
        {UserMfa.reviewed_at: _now()}, synchronize_session=False)
    second_step.audit(session, user, "access_reviewed", user)
    tokens = {r["key"] for r in rows if r["kind"] == "token"} & set(end_tokens)
    session.commit()
    for key in tokens:
        oauth.revoke_pat(session, user, key.partition(":")[2])
    return True

