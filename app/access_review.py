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

from sqlalchemy import func, or_

from app import household_sharing, households, integrations, managed_accounts, scope, support
from app.models import (AccountEvent, Household, HouseholdMember, OAuthGrant, PersonalApiToken, Trip,
                        TripMember, TripTraveler, User, UserIntegration, UserMfa)

PATH = "/account/access"


def _now() -> datetime:
    return datetime.now(timezone.utc)


MANAGERS_CAN = ("can invite and remove people, approve logins, open and change the profiles of its "
                "people without a login, add them to trips, look after its managed accounts and "
                "view the trips those own, and close it")
DONE_TO_ONE = {"made": "an account was made", "entered": "its password was chosen with a sign-in link "
               "a manager made", "released": "it was released"}
LOOKS_AFTER_YOU = ("manages your account: can view the trips you own, make a sign-in link for it, "
                   "sign it out, turn it off, clear its second step, delete it and release it")


def _trips(session, user) -> dict[str, Trip]:
    # Their own, and for an admin those nobody owns, which admins answer for.
    # Never one seen through support access: narrower than `scope.trip_filter`. Nor
    # one joined on another server, which is its host's to share (SPEC-14).
    whose = Trip.owner_id == user.id
    if scope.is_admin(user):
        whose = or_(whose, Trip.owner_id.is_(None))
    return {t.id: t for t in session.query(Trip).filter(whose, scope.not_linked())}


def items(session, user) -> list[dict]:
    """{key, kind, title, about, at, …} for each, in the order shown. `key` names
    it in the page's form; `without`: a second step wasn't passed when it was made."""
    from app import oauth, trip_links, trip_sharing
    trips = _trips(session, user)
    out: list[dict] = []

    def add(kind, id_, title, about, at=None, **more):
        out.append({"key": f"{kind}:{id_}", "kind": kind, "title": title, "about": about,
                    "at": at, "without": False, "paused": False, "fixed": False, **more})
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
            add("share", member.id, who.username, f"can view “{trip.name}”"
                + (", which you share with your household" if member.via_household else ""),
                member.created_at)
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
    for c in (session.query(UserIntegration).filter(UserIntegration.user_id == user.id)
              .order_by(UserIntegration.kind)):
        # Whoever typed the address gets what is committed, for as long as it's on.
        add("connection", c.kind, integrations.LABELS[c.kind],
            f"at {c.base_url}: " + ("gets what you commit" if c.enabled else "turned off"),
            c.created_at)
    _household_rows(session, user, add)
    if scope.support_live(user):
        until = support.until(user)
        add("support", "on", "The server's admins", "can look at your trips and Inbox, "
            + (f"until {until:%-d %b %Y, %H:%M} UTC" if until else "until you turn it off"),
            session.query(func.max(AccountEvent.at)).filter(
                AccountEvent.user_id == user.id, AccountEvent.action == "sharing_on").scalar())
    return out


def _household_rows(session, user, add) -> None:
    """For its managers, and whoever once made one: who else manages it, who was
    asked to join, and what was done there lately. `fixed`: no Remove button, since
    no manager takes another's place away (D-288)."""
    me = session.get(HouseholdMember, user.id)
    manages = me is not None and me.role == households.MANAGER
    theirs = {m.user_id: m for m in households.to_answer(session, user)}
    rows = {m.user_id: m for m in session.query(HouseholdMember).filter(
        HouseholdMember.household_id == me.household_id, HouseholdMember.role == households.MANAGER,
        HouseholdMember.user_id != user.id)} if manages else {}
    rows.update(theirs)
    names = dict(session.query(User.id, User.username).filter(User.id.in_(rows)).all())
    homes = dict(session.query(Household.id, Household.name).all()) if rows else {}
    if me is not None and me.managed:             # nothing is hidden from them (SPEC-16 §4.1)
        for who in scope.managers_of(session, user.id):
            add("managed", who.id, who.username, LOOKS_AFTER_YOU, me.joined_at, fixed=True)
    for m in sorted(rows.values(), key=lambda m: names.get(m.user_id, "")):
        waits = households.waits(session, m)
        add("manager", m.user_id, names.get(m.user_id, ""),
            f"manages the household “{homes.get(m.household_id, '')}”: "
            + ("can do nothing there until you've looked" if waits else MANAGERS_CAN),
            m.manager_at, paused=waits, without=waits, fixed=m.user_id not in theirs)
    for a in managed_accounts.to_answer(session, user):
        did = " and ".join(DONE_TO_ONE[w] for w in a["whats"])
        add("account", a["id"], a["username"],
            f"{did}, {'in your household' if a['managed'] else 'and your household no longer manages it'}: "
            "nobody can sign in to it until you've looked. “Not us” closes it"
            + ("" if a["managed"] else ", and only an admin can open it again"), a["at"],
            without=True, paused=True)
    _sharing_rows(session, user, me, add)
    doubted = households.doubted(session, user)
    for p in doubted:
        if p["login"]:
            add("login", p["id"], p["login"], f"got a login as {p['name']}, approved by you: is on "
                "your trips only once you've looked", p["at"], without=True, paused=True)
        else:
            add("person", p["id"], p["name"], f"brought into the household “{p['household']}” by "
                "you: closed to its other managers until you've looked", p["at"],
                without=True, paused=True)
    if not manages or households.waits(session, me):
        return
    for i in households.waiting(session, me.household_id):
        add("invite", i.id, i.typed or "A one-time link",
            "invited to join the household as a member", i.created_at)
    asked = {p["id"] for p in doubted}
    for e in households.lately(session, me.household_id):
        if e["person_id"] in asked:
            continue                             # above, with a button
        who = "you" if e["by_id"] == user.id else e["by"]
        add("done", e["id"], e["name"],
            (f"an account for the household to manage, made by {who}" if e["made"] else
             f"got a login for one of the household's people, approved by {who}: is on their "
             "trips owned by that account" if e["login"] else
             f"added to the household by {who}: its managers can open their homes, travel "
             "details, packing and preferences"), e["at"], fixed=True)


def _sharing_rows(session, user, me, add) -> None:
    """Sharing new trips with the household (D-300): whether they do, and who would be
    shared with once a manager says that they belong there."""
    if me is None:
        return
    if me.shares_since is not None:
        add("sharing", "on", "Everyone in your household",
            "can view the new trips you make, whoever joins later too", me.shares_since,
            without=me.shares_with != households.STEP)
    elif at := household_sharing.stopped(session, user, me):
        add("sharing", "stopped", "Sharing new trips with your household",
            "was turned off, because only your password had turned it on. If that was you, turn "
            "it on again under Settings, Household", at, fixed=True)
    members = households.members_to_answer(session, user)
    names = dict(session.query(User.id, User.username).filter(
        User.id.in_([m.user_id for m in members])).all())
    for m in members:
        add("member", m.user_id, names.get(m.user_id, ""), "joined your household: sees no trips "
            "shared with it, and shares none, until you've looked", m.joined_at, without=True, paused=True,
            fixed=m.role == households.MANAGER)


def household(session, user) -> dict | None:
    """For information: being in a household opens no trip by itself (D-280). What
    its managers can do is in `items`."""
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
    return authn.digest("access", sorted([r["key"], r["title"], r["about"], r["paused"]] for r in rows))


def due(session, user, passed: bool = False) -> bool:
    """Is there something for this person to look at? Asked of everyone on Home.
    `passed`: their session began with a second step."""
    from app import trip_links
    if getattr(user, "id", None) is None:
        return False
    waiting = session.query(UserMfa.id).filter(
        UserMfa.user_id == user.id, UserMfa.confirmed_at.isnot(None), UserMfa.proven.is_(True),
        UserMfa.reviewed_at.is_(None)).first() is not None
    return (waiting or user.access_review == WAITING
            or (passed and not user.access_review and _vouched(session, user)
                and bool(items(session, user)))
            or bool(households.to_answer(session, user) or households.doubted(session, user)
                    or managed_accounts.to_answer(session, user)
                    # Only the ones they let in: the others' are on the household's page.
                    or any(m.invited_by == user.id
                           for m in households.members_to_answer(session, user)))
            or any(link.joined_at is not None and trip_links.paused(session, link, trip)
                   for link, trip in trip_links.reviewable(session, user)))


WAITING, DONE = "waiting", "done"


def _vouched(session, user) -> bool:
    """Someone whose sign-in provider asks for the second step has none here to
    set up, so nothing else would bring them to this page."""
    return session.query(UserMfa.id).filter(UserMfa.user_id == user.id,
                                            UserMfa.confirmed_at.isnot(None)).first() is None


def first_vouched(session, user) -> bool:
    """At a sign-in whose provider says a second step was used: is it the first,
    with something to look at? The page is offered once; Home keeps its line."""
    if user.access_review or not _vouched(session, user):
        return False
    user.access_review = WAITING if items(session, user) else DONE
    session.commit()
    return user.access_review == WAITING


def step_proven(session, user) -> None:
    """The person's second step shows it's them from now on. In the caller's
    transaction, so nothing made in between is missed."""
    from app import trip_links
    row = (session.query(UserMfa).filter_by(user_id=user.id).populate_existing().one_or_none())
    if row is None or not row.proven or row.confirmed_at is None or row.reviewed_at is not None:
        return
    trip_links.step_proven(session, user)
    households.step_proven(session, user)
    if not items(session, user):
        row.reviewed_at = _now()                    # nothing to ask about
    session.flush()


def remove(session, user, key: str) -> bool:
    """Take one thing away. False when it isn't this person's, or is gone."""
    from app import oauth, trip_links, trip_sharing
    from app.trips import who
    if key not in {r["key"] for r in items(session, user) if not r["fixed"]}:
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
    elif kind == "sharing":
        household_sharing.turn(session, user, False)
    elif kind == "member":
        households.remove(session, user, id_)
    elif kind == "manager":
        households.refuse_manager(session, user, id_)
    elif kind in ("person", "login"):
        households.take_back(session, user, int(id_))
    elif kind == "account":
        managed_accounts.take_back(session, user, id_)
    elif kind == "invite":
        households.cancel_invite(session, user, id_)
    elif kind == "connection":
        integrations.delete(session, integrations.get(session, user.id, id_))
        session.commit()
    elif kind == "support":
        support.revoke(session, user)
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
    for r in rows:
        id_ = r["key"].partition(":")[2]
        if r["kind"] == "manager" and not r["fixed"]:
            households.confirm_manager(session, user, id_)
        elif r["kind"] == "member":
            households.confirm_member(session, user, id_)
        elif r["kind"] in ("person", "login"):
            households.stand_by(session, user, int(id_))
        elif r["kind"] == "account":
            managed_accounts.stand_by(session, user, id_)
    user.access_review = DONE
    session.query(UserMfa).filter(UserMfa.user_id == user.id, UserMfa.proven.is_(True)).update(
        {UserMfa.reviewed_at: _now()}, synchronize_session=False)
    second_step.audit(session, user, "access_reviewed", user)
    tokens = {r["key"] for r in rows if r["kind"] == "token"} & set(end_tokens)
    session.commit()
    for key in tokens:
        oauth.revoke_pat(session, user, key.partition(":")[2])
    return True

