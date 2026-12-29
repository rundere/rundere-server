"""Run·dere — this server's identity (SPEC-14 D-284).

A random id, made once and kept in `server_settings` as `server:id`. Linked
trips and imports use it to recognise a server whose address changed. It is not
a secret and proves nothing by itself: anyone can read it at
`/.well-known/rundere`, and any server can claim it.

A restored backup keeps its id, which is right: it is the same server. A copy
that runs beside the original (a test server filled from the real one's
database) is a second server, and needs its own: `python -m app.cli server-id --new`.
"""
from __future__ import annotations

import uuid

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db import SessionLocal

KEY = "server:id"
# The /link/v1 versions this server answers while hosting is on (SPEC-14 §5.2).
LINK_VERSIONS: tuple[int, ...] = (1,)

router = APIRouter()


def server_id(session: Session | None = None) -> str:
    """This server's id, made the first time it is asked for. That has its own
    session: the id is committed before anyone hears it, whatever the caller
    then does with its own work.

    Whoever has a `session` open passes it, and it is read there. Requests that
    each hold a connection while they wait for a second one can take the whole
    pool and then wait for each other. The app makes the id when it starts, so
    this finds it; still, ask before taking a lock."""
    from app.models import ServerSetting
    if session is not None:
        known = session.query(ServerSetting.value).filter(ServerSetting.key == KEY).scalar()
        if known is not None:
            return known
    with SessionLocal() as session:
        row = session.get(ServerSetting, KEY)
        if row is not None:
            return row.value
        session.add(ServerSetting(key=KEY, value=str(uuid.uuid4())))
        try:
            session.commit()
        except IntegrityError:               # another worker made it first
            session.rollback()
        return session.get(ServerSetting, KEY, populate_existing=True).value


def replace(session: Session) -> str:
    """Give this server a new id, for a copy of another server. The caller
    commits."""
    from app.models import ServerSetting, _now
    row = session.get(ServerSetting, KEY) or ServerSetting(key=KEY)
    row.value, row.updated_at = str(uuid.uuid4()), _now()
    session.add(row)
    return row.value


@router.get("/.well-known/rundere")
def well_known() -> JSONResponse:
    """Public. No app version and no names (SPEC-14 §5.2)."""
    from app import trip_links
    versions = list(LINK_VERSIONS) if trip_links.hosting() else []
    return JSONResponse({"server_id": server_id(), "link": {"versions": versions}},
                        headers={"Cache-Control": "no-store"})
