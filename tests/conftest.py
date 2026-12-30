"""Session-wide test env, loaded by pytest BEFORE any test module is imported.

Why this exists: app.config.settings is a singleton built at first import of
app.config. Individual test files setting os.environ afterward has no effect
once a different test file (imported earlier, e.g. alphabetically) has
already triggered that first import. Centralizing here removes the ordering
dependency entirely.
"""
import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="tx-tests-")
os.environ.setdefault("TX_DATABASE_URL", f"sqlite:///{_TMP}/tests.sqlite3")
os.environ.setdefault("TX_INGEST_RATE_LIMIT", "5")
# Captures must not start background extraction in unrelated tests; the auto-process
# tests turn it on themselves (D-158).
os.environ.setdefault("TX_AUTO_PROCESS", "false")
# Sign-in is on by default (D-203); the suite starts with it off and the auth
# tests turn it on themselves, as they always have.
os.environ.setdefault("TX_AUTH_REQUIRED", "false")
# No live road routing in tests (resolve/routing.py); tests stub it.
os.environ.setdefault("TX_OSRM_URL", "")
# No live exchange rates (app/rates.py, D-195); tests stub rates.fetch.
os.environ.setdefault("TX_FRANKFURTER_URL", "")
# …nor place search: the default is a name that a real network may take seconds to refuse.
os.environ.setdefault("TX_PHOTON_URL", "http://127.0.0.1:9")
# …nor live map tiles (app/trips/maps.py draws a schematic background instead).
os.environ.setdefault("TX_MAP_TILE_URL", "")

import pytest  # noqa: E402


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "email_gate: keep the local-account email check on (D-220)")


@pytest.fixture(autouse=True)
def _email_gate_off(request):
    """A local account without an email is asked for one at every web visit
    (D-220). Most tests make such accounts as fixtures, so the suite starts with
    that check off, like sign-in above; tests marked `email_gate` keep it on.

    Patched by hand rather than with `monkeypatch`: requesting that fixture here
    would make every test's own monkeypatch undo run after its other fixtures'
    teardown, and settings a fixture restores would be overwritten."""
    if request.node.get_closest_marker("email_gate"):
        yield
        return
    try:
        from app import authn
    except ImportError:                         # bare host without the app's deps
        yield
        return
    real = authn.needs_email
    authn.needs_email = lambda user: False
    try:
        yield
    finally:
        authn.needs_email = real


@pytest.fixture(autouse=True, scope="session")
def _no_upgrade_steps():
    """The one-time upgrade steps (app/upgrade.py) would locate every test
    activity against a live Photon in the background; their tests call
    `upgrade.run` themselves."""
    try:
        from app import upgrade
    except ImportError:                         # bare host without the app's deps
        yield
        return
    real = upgrade.start
    upgrade.start = lambda session_factory: False
    try:
        yield
    finally:
        upgrade.start = real


@pytest.fixture(autouse=True, scope="module")
def _settings_as_they_were():
    """What a file changes in the settings ends with it. Many set them directly, and one
    that forgets to put one back would change the files after it."""
    try:
        from app.config import settings
    except ImportError:                         # bare host without the app's deps
        yield
        return
    were = dict(vars(settings))
    yield
    vars(settings).clear()
    vars(settings).update(were)


@pytest.fixture(scope="module")
def no_travellers_left():
    """For a file whose tests can leave one behind: a purged account's traveller stays as a
    guest nobody owns. The resolver matches an ownerless booking against every traveller on
    the server, so a single one changes how other files' bookings resolve."""
    from app.db import SessionLocal
    from app.models import TravelerIdentity
    with SessionLocal() as s:
        before = [i for (i,) in s.query(TravelerIdentity.id)]
    yield
    with SessionLocal() as s:
        s.query(TravelerIdentity).filter(TravelerIdentity.id.notin_(before)).delete(
            synchronize_session=False)
        s.commit()


@pytest.fixture(autouse=True, scope="module")
def _no_stale_traveller_links():
    """SQLite gives a deleted traveller's id to the next one. Whatever an earlier file
    left linked to a deleted traveller (an account, a trip, a cost) would then be about
    one of this file's people. And a server has one owner's
    traveller (`self`): one left behind would be found before this file's own."""
    if "app.db" in sys.modules:
        from sqlalchemy import inspect
        from app.db import SessionLocal, engine
        from app.models import Base, TravelerIdentity, User
        if inspect(engine).has_table("users") and inspect(engine).has_table("traveler_identities"):
            with SessionLocal() as s:
                s.query(User).filter(User.traveler_id.isnot(None), User.traveler_id.notin_(
                    s.query(TravelerIdentity.id))).update({"traveler_id": None},
                                                          synchronize_session=False)
                there = set(inspect(engine).get_table_names())
                for table in reversed(Base.metadata.sorted_tables):
                    for key in {"traveler_id", "payer_id"} & set(table.c.keys()):
                        if table.name in there and table.name != "users":
                            s.execute(table.delete().where(table.c[key].isnot(None), table.c[
                                key].notin_(s.query(TravelerIdentity.id).scalar_subquery())))
                s.query(TravelerIdentity).filter_by(kind="self").update(
                    {"kind": "guest"}, synchronize_session=False)
                s.commit()
    yield
