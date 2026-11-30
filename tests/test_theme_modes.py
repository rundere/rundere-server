"""SPEC-8 §15, D-257 / D-258 (YONDER-416) — Surprise me rotates a person's travel
theme every day or every week, the same on every device and never Base; an admin
chooses the theme new accounts start with. Invented accounts only."""
import json
import sys
import uuid
from datetime import date, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import themes  # noqa: E402

POOL = ["alpha", "bravo", "charlie", "delta"]


@pytest.fixture()
def pool(monkeypatch):
    monkeypatch.setattr(themes, "ids", lambda: ["base", *POOL])


def test_the_rotation_is_stable_and_seeded_by_a_real_hash(pool):
    """A golden value: Python's own hash() is salted per process, so workers would
    disagree; sha256 of the account id doesn't."""
    assert themes.rotation("user-0001", date(2031, 3, 3)) == "delta"
    assert themes.rotation("user-0001", date(2031, 3, 4)) == "alpha"


def test_two_days_in_a_row_never_repeat_and_base_never_comes_up(pool):
    day = date(2031, 1, 1)
    seen = [themes.rotation("someone", day + timedelta(days=i)) for i in range(40)]
    assert all(a != b for a, b in zip(seen, seen[1:]))
    assert set(seen) == set(POOL)


def test_a_week_holds_one_theme_monday_to_sunday_and_the_next_differs(pool):
    monday = date(2031, 12, 29)                    # its Sunday is in the next year
    week = {themes.rotation("someone", monday + timedelta(days=i), "week") for i in range(7)}
    assert len(week) == 1
    nxt = themes.rotation("someone", monday + timedelta(days=7), "week")
    assert nxt not in week


def test_people_start_in_different_places(pool):
    day = date(2031, 6, 1)
    assert len({themes.rotation(f"person-{i}", day) for i in range(30)}) > 1


def test_no_travel_theme_means_no_rotation(monkeypatch):
    monkeypatch.setattr(themes, "ids", lambda: ["base"])
    assert themes.rotation("someone", date(2031, 6, 1)) is None


def test_modes_are_never_theme_ids():
    assert not set(themes.MODES) & set(themes.ids())
    assert themes.is_choice("random") and themes.is_choice("next-trip")
    assert themes.is_fallback("random") and not themes.is_fallback("next-trip")
    assert not themes.is_choice("boats")


def test_a_package_named_like_a_mode_is_ignored(monkeypatch, tmp_path):
    manifest = tmp_path / "themes.json"
    manifest.write_text(json.dumps({"themes": [{"id": "random", "kind": "travel"},
                                               {"id": "coast", "kind": "travel"}]}))
    monkeypatch.setattr(themes, "MANIFEST", manifest)
    themes._load.cache_clear()
    try:
        assert themes.ids() == ["base", "coast"]
    finally:
        themes._load.cache_clear()


def test_a_fixed_theme_needs_no_lookup(monkeypatch):
    from types import SimpleNamespace as NS

    import app.db
    monkeypatch.setattr(app.db, "SessionLocal", lambda: (_ for _ in ()).throw(AssertionError))
    travel = next(t for t in themes.ids() if t != themes.BASE)
    assert themes.for_account(NS(id="x", ui_theme=travel)) == travel


try:
    from fastapi.testclient import TestClient
    DEPS = True
except ImportError:
    DEPS = False

if DEPS:
    from app import authn
    from app.config import settings
    from app.db import SessionLocal, engine
    from app.main import app
    from app.models import Base, ServerSetting, User

    Base.metadata.create_all(engine)
    settings.auth_cookie_secure = False
    PW = "pw-theme-modes-test"
    TRAVEL = [t for t in themes.ids() if t != themes.BASE]

    @pytest.fixture()
    def people(monkeypatch):
        monkeypatch.setattr(settings, "auth_required", True)
        tag = uuid.uuid4().hex[:6]
        with SessionLocal() as s:
            s.query(ServerSetting).filter_by(key=themes.DEFAULT_KEY).delete()
            made = {n: User(username=f"tmo-{n}-{tag}", auth_source="local",
                            password_hash=authn.hash_password(PW), is_admin=(n == "admin"),
                            email=f"tmo-{n}-{tag}@example.test")
                    for n in ("admin", "ann")}
            s.add_all(made.values())
            s.commit()
            ids = {n: u.id for n, u in made.items()}
            names = {n: u.username for n, u in made.items()}
        yield ids, names, tag
        with SessionLocal() as s:
            s.query(ServerSetting).filter_by(key=themes.DEFAULT_KEY).delete()
            s.query(User).filter(User.username.like(f"tmo-%-{tag}")).delete(
                synchronize_session=False)
            s.commit()

    def _web(username):
        c = TestClient(app)
        r = c.post("/login", data={"username": username, "password": PW, "next": "/"},
                   follow_redirects=False)
        assert r.status_code == 303, r.text
        return c

    def _bearer(uid):
        with SessionLocal() as s:
            return {"Authorization": f"Bearer {authn.issue_access_token(s.get(User, uid))}"}

    def test_the_apps_turn_on_surprise_me_weekly(people):
        ids, _, _ = people
        h = _bearer(ids["ann"])
        r = TestClient(app).patch("/api/v1/auth/me", headers=h,
                                  json={"ui_theme": "random", "theme_every": "week"})
        assert r.status_code == 200, r.text
        me = r.json()
        assert me["ui_theme"] == "random" and me["theme_every"] == "week"
        assert me["resolved_theme"] in TRAVEL
        bad = TestClient(app).patch("/api/v1/auth/me", headers=h, json={"theme_every": "hour"})
        assert bad.status_code == 422
        assert TestClient(app).patch("/api/v1/auth/me", headers=h,
                                     json={"ui_theme": "next_trip"}).status_code == 422
        caps = TestClient(app).get("/api/v1/auth/methods").json()["capabilities"]
        assert "theme_surprise" in caps

    def test_the_web_picker_saves_surprise_me_and_draws_todays_theme(people):
        _, names, _ = people
        c = _web(names["ann"])
        r = c.post("/account/appearance", data={"ui_theme": "random", "theme_every": "day",
                                                "scenery": "1"}, follow_redirects=False)
        assert r.status_code == 303 and "msg=" in r.headers["location"]
        page = c.get("/account").text
        assert 'value="random" checked' in page and "Surprise me" in page
        drawn = page.split('data-travel="', 1)[1].split('"', 1)[0]
        assert drawn in TRAVEL

    def test_an_admin_sets_the_theme_new_accounts_start_with(people):
        ids, names, tag = people
        assert _web(names["ann"]).post("/account/default-theme",
                                       data={"default_theme": TRAVEL[0]},
                                       follow_redirects=False).status_code == 403
        c = _web(names["admin"])
        r = c.post("/account/default-theme", data={"default_theme": TRAVEL[0]},
                   follow_redirects=False)
        assert r.status_code == 303 and "msg=" in r.headers["location"]
        assert c.post("/account/default-theme", data={"default_theme": "boats"},
                      follow_redirects=False).headers["location"].startswith("/account?err=")
        with SessionLocal() as s:
            fresh = User(username=f"tmo-new-{tag}", auth_source="local")
            s.add(fresh)
            s.commit()
            assert fresh.ui_theme == TRAVEL[0]                      # new: the default
            assert s.get(User, ids["ann"]).ui_theme == "base"       # existing: unchanged

    def test_a_removed_theme_falls_back_to_the_server_default(people):
        ids, _, _ = people
        with SessionLocal() as s:
            themes.set_default_choice(s, TRAVEL[-1], None)
            ann = s.get(User, ids["ann"])
            ann.ui_theme = "retired-package"
            s.commit()
            assert themes.for_account(ann, s) == TRAVEL[-1]
            s.query(ServerSetting).filter_by(key=themes.DEFAULT_KEY).delete()
            s.commit()
            assert themes.for_account(ann, s) == themes.BASE
