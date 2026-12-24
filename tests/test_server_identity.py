"""SPEC-14 D-284 — this server's id, and the `origins` table that remembers
other servers' ids (§6.1)."""
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402

from app import models as m, server_identity  # noqa: E402
from app.cli import main as cli  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402

m.Base.metadata.create_all(engine)


@pytest.fixture
def no_id():
    with SessionLocal() as s:
        s.query(m.ServerSetting).filter_by(key=server_identity.KEY).delete()
        s.commit()


@pytest.mark.parametrize("demo", (False, True))
def test_anyone_can_read_the_id_and_nothing_else(no_id, monkeypatch, demo):
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "demo_mode", demo)
    c = TestClient(app, follow_redirects=False)
    r = c.get("/.well-known/rundere")
    assert r.status_code == 200
    body = r.json()
    uuid.UUID(body["server_id"])
    # Exactly this: no app version, no names, no link version while hosting is off.
    assert body == {"server_id": server_identity.server_id(), "link": {"versions": []}}
    assert c.get("/.well-known/rundere").json() == body


def test_two_workers_starting_together_agree(no_id, monkeypatch):
    """The slower one finds the row taken when it commits, and uses that id."""
    real, winner = uuid.uuid4, []

    def slow():
        if not winner:
            winner.append(str(real()))
            with SessionLocal() as s:
                s.add(m.ServerSetting(key=server_identity.KEY, value=winner[0]))
                s.commit()
        return real()
    monkeypatch.setattr(server_identity.uuid, "uuid4", slow)
    assert server_identity.server_id() == winner[0]


def test_a_copied_server_can_be_given_its_own_id(no_id, capsys):
    assert cli(["server-id"]) == 0
    first = capsys.readouterr().out.strip()
    assert cli(["server-id", "--new"]) == 0
    second = capsys.readouterr().out.strip()
    assert first != second and server_identity.server_id() == second


def test_an_origin_is_one_row_per_person_and_use():
    """A second import finds the first; another person's, or a linked trip of
    the same original, is a row of its own. An unknown server counts as one."""
    users = [str(uuid.uuid4()) for _ in range(2)]

    def add(user, via="import", **kw):
        with SessionLocal() as s:
            s.add(m.Origin(user_id=user, via=via, kind="trip", origin_id="t-1",
                           local_id=str(uuid.uuid4()), **kw))
            s.commit()
    try:
        add(users[0], server_id="srv")
        add(users[1], server_id="srv")
        add(users[0], via="link", server_id="srv")
        add(users[0])
        for again in ({"server_id": "srv"}, {}):
            with pytest.raises(IntegrityError):
                add(users[0], **again)
    finally:
        with SessionLocal() as s:
            s.query(m.Origin).filter(m.Origin.user_id.in_(users)).delete()
            s.commit()
