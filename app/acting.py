"""Whose profile a profile page shows (4.1): acting for someone without a login.

The home, travel, packing and discovery profile pages show the viewer's OWN
profile. With `?for=<traveler_id>` some people may open and change another
traveller's: a household's manager, for a person without a login in it (SPEC-16
§4), and an admin, for someone else with no account yet. Never a traveller with
an account: since D-211 people set up their own profiles, and neither support
access nor a household changes that. Who may is `scope.can_act_for`, for the web
and the API alike.

- **Reading** with a `for` that isn't allowed shows the viewer's own page.
- **Writing** with one is a 404. It must never fall back to their own profile:
  a form opened before they stopped being a manager would save the child's
  answers over theirs. The rule is asked again when the change is made, and
  `hold` keeps the answer true until it is saved. So does `hold_own` for a
  person's own page, which an admin may be unlinking them from.

Pages keep the choice by carrying `acting.qs` ("?for=5" or "") on their links
and form/HTMX URLs.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app import households, scope
from app.models import TravelerIdentity, User


class CantAct(HTTPException):
    """A profile page saved for someone this person may not act for, or not any
    more: a page left open while they stepped down, or while the person got a
    login. app/main.py answers with a page that says nothing was saved. The same
    for anyone else's id and for one that doesn't exist."""
    def __init__(self):
        super().__init__(status_code=404, detail="not found")


@dataclass
class Acting:
    traveler: TravelerIdentity | None      # whose profile the page shows
    account: object                        # whose eyes and hands (D-294, who.PARTS): the
    #   reader's id for their own, None when acting for someone, who.ANYONE with auth off
    for_id: int | None = None              # set when acting for someone else
    choices: list[dict] = field(default_factory=list)   # the selector's options
    owner_mode: bool = False               # auth off: the deployment owner's
    refused: bool = False                  # `for` named someone they can't act for

    @property
    def qs(self) -> str:
        return f"?for={self.for_id}" if self.for_id is not None else ""

    @property
    def is_other(self) -> bool:
        return self.for_id is not None

    @property
    def role(self) -> str:
        """What lets them: a household's person is only ever its managers' (scope)."""
        return "a household manager" if self.traveler.household_id else "an admin"


def _self_identity(session: Session) -> TravelerIdentity | None:
    return (session.query(TravelerIdentity).filter(TravelerIdentity.kind == "self")
            .order_by(TravelerIdentity.id).first())


def eligible_travelers(session: Session, user: User) -> list[TravelerIdentity]:
    """The people whose profiles this person may manage, for the selector: their
    own, if there is anybody else."""
    others = (session.query(TravelerIdentity)
              .filter(scope.acts_for_filter(session, user)).all())
    own = session.get(TravelerIdentity, user.traveler_id) if user.traveler_id else None
    if own is not None and not own.generic and (others or scope.is_admin(user)):
        others.append(own)
    return sorted(others, key=lambda t: t.display_name)


def hold(session: Session, user, traveler_id: int) -> TravelerIdentity | None:
    """The person `user` is about to change something for, or None when they may
    not. Holds the household, then the person, until the transaction ends, in the
    order every change in app/households.py does. So a manager who steps down, or
    an account that gets linked, comes either before this (None) or after the
    change is saved. Call it right before writing: nothing slow may follow."""
    session.flush()
    where = session.query(TravelerIdentity).filter(TravelerIdentity.id == traveler_id)
    found = where.with_entities(TravelerIdentity.household_id).first()
    if found is None or (found[0] is not None and not households._lock(session, found[0])):
        return None
    where.update({"display_name": TravelerIdentity.display_name}, synchronize_session=False)
    session.expire_all()
    row = session.get(TravelerIdentity, traveler_id)
    # In another household than the one held: it moved meanwhile.
    if row is None or row.household_id != found[0]:
        return None
    return row if scope.can_act_for(session, user, traveler_id) else None


def hold_own(session: Session, user) -> TravelerIdentity:
    """`user`'s own traveller, held until the transaction ends, for saving something
    of their own. Raises CantAct when the account was unlinked or moved since the
    request began: what it saves would be shown to whoever looks after the traveller
    now (D-294). Call it right before writing, as `hold`."""
    tid = user.traveler_id
    session.flush()
    session.query(TravelerIdentity).filter(TravelerIdentity.id == tid).update(
        {"kind": TravelerIdentity.kind}, synchronize_session=False)
    row = None
    if session.query(User.traveler_id).filter(User.id == user.id).scalar() == tid:
        row = session.get(TravelerIdentity, tid, populate_existing=True)
    if row is None:
        session.rollback()                 # let go before the page that says so is made
        raise CantAct
    return row


def acting_for(session: Session, request, *, write: bool = False) -> Acting:
    user = scope.user_of(request)
    if user is None:                                   # auth off: single-user
        from app.trips import who
        return Acting(traveler=_self_identity(session), owner_mode=True, account=who.ANYONE)
    want = (request.query_params.get("for") or "").strip()
    for_id = int(want) if want.isascii() and want.isdigit() and len(want) < 10 else None
    if write and want and for_id != user.traveler_id:
        if for_id is None or hold(session, user, for_id) is None:
            session.rollback()             # what `hold` took, before the page is made
            raise CantAct
    elif write and user.traveler_id is not None:
        hold_own(session, user)
    own = session.get(TravelerIdentity, user.traveler_id) if user.traveler_id else None
    choices = eligible_travelers(session, user)
    chosen = next((t for t in choices if t.id == for_id), None) if for_id is not None else None
    is_other = chosen is not None and (own is None or chosen.id != own.id)
    opts = [{"id": t.id, "name": t.display_name,
             "account": "you" if own is not None and t.id == own.id else None,
             "selected": (t.id == chosen.id) if is_other else (own is not None and t.id == own.id)}
            for t in choices]
    return Acting(traveler=chosen if is_other else own,
                  for_id=chosen.id if is_other else None, choices=opts,
                  account=None if is_other else user.id,
                  refused=bool(want) and chosen is None and for_id != user.traveler_id)
