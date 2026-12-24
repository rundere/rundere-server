"""Yonder 4.0 Phase 1b — OIDC client (SPEC-4 D-118).

No live IdP: the deterministic helpers are tested directly, and the login →
callback flow runs with discovery/exchange/decode stubbed. SQLite via conftest.
"""
import base64
import hashlib
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    from fastapi.testclient import TestClient
    DEPS = True
except ImportError:
    DEPS = False

if DEPS:
    from app import authn, oidc
    from app.config import settings
    from app.db import SessionLocal, engine
    from app.main import app
    from app.models import Base, TravelerIdentity, User

    Base.metadata.create_all(engine)
    settings.auth_cookie_secure = False

    def _enable_oidc():
        settings.oidc_enabled = True
        settings.oidc_issuer = "https://idp.test"
        settings.oidc_client_id = "yonder"
        settings.oidc_client_secret = "shh"

    _DISCO = {"issuer": "https://idp.test",
              "authorization_endpoint": "https://idp.test/authorize",
              "token_endpoint": "https://idp.test/token"}

    # ------------------------------------------------------------------ helpers
    def test_pkce_challenge_is_s256_of_verifier():
        v, c = oidc.new_pkce()
        expected = base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode()
        assert c == expected

    def test_validate_claims(monkeypatch):
        _enable_oidc()
        monkeypatch.setattr(oidc, "discovery", lambda: _DISCO)
        good = {"iss": "https://idp.test", "aud": "yonder",
                "exp": time.time() + 60, "nonce": "N"}
        assert oidc.validate_claims(good, "N") is None
        assert oidc.validate_claims({**good, "iss": "https://evil"}, "N")
        assert oidc.validate_claims({**good, "aud": "someoneelse"}, "N")
        assert oidc.validate_claims({**good, "exp": time.time() - 100}, "N")
        assert oidc.validate_claims(good, "different-nonce")

    def test_user_fields_maps_admin_group():
        settings.oidc_admin_group = "yonder-admins"
        try:
            f = oidc.user_fields({"sub": "s1", "preferred_username": "alice",
                                  "email": "a@e.com", "groups": ["yonder-admins"]})
            assert f == {"sub": "s1", "username": "alice", "email": "a@e.com", "is_admin": True}
            assert oidc.user_fields({"sub": "s2", "preferred_username": "bob"})["is_admin"] is False
        finally:
            settings.oidc_admin_group = ""

    def test_provision_oidc_user_create_adopt_upgrade():
        with SessionLocal() as s:
            s.query(User).filter(User.username.in_(["ssonew", "localdude"])).delete()
            s.commit()
            # new provision
            u = authn.provision_oidc_user(s, sub="abc", username="ssonew", email="e@e.com")
            assert u.auth_source == "oidc" and u.external_subject == "oidc:abc"
            # idempotent by subject
            assert authn.provision_oidc_user(s, sub="abc", username="ssonew").id == u.id
            # adopt an existing same-named local account + upgrade to admin
            s.add(User(username="localdude", password_hash=authn.hash_password("x"),
                       auth_source="local"))
            s.commit()
            adopted = authn.provision_oidc_user(s, sub="xyz", username="localdude", is_admin=True)
            assert adopted.external_subject == "oidc:xyz" and adopted.is_admin
            # auto-create off => unknown user is refused
            settings.oidc_auto_create = False
            try:
                assert authn.provision_oidc_user(s, sub="new2", username="stranger") is None
            finally:
                settings.oidc_auto_create = True

    # ------------------------------------------------------------------ flow
    def test_login_redirects_to_idp(monkeypatch):
        _enable_oidc()
        monkeypatch.setattr(oidc, "discovery", lambda: _DISCO)
        c = TestClient(app)
        r = c.get("/oidc/login?next=/trips", follow_redirects=False)
        assert r.status_code == 303
        loc = urlparse(r.headers["location"])
        q = parse_qs(loc.query)
        assert loc.netloc == "idp.test" and loc.path == "/authorize"
        assert q["client_id"] == ["yonder"] and q["code_challenge_method"] == ["S256"]
        assert "yonder_oidc" in c.cookies

    def test_callback_provisions_and_signs_in(monkeypatch):
        _enable_oidc()
        monkeypatch.setattr(oidc, "discovery", lambda: _DISCO)
        monkeypatch.setattr(oidc, "exchange_code",
                            lambda code, uri, verifier: {"id_token": "h.p.s"})
        monkeypatch.setattr(oidc, "decode_id_token",
                            lambda t: {"sub": "flow1", "preferred_username": "flowuser",
                                       "email": "f@e.com"})
        monkeypatch.setattr(oidc, "validate_claims", lambda claims, nonce: None)
        with SessionLocal() as s:
            s.query(User).filter_by(username="flowuser").delete()
            s.commit()
        c = TestClient(app)
        r = c.get("/oidc/login?next=/trips", follow_redirects=False)
        state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
        cb = c.get(f"/oidc/callback?code=thecode&state={state}", follow_redirects=False)
        assert cb.status_code == 303 and cb.headers["location"] == "/trips"
        assert settings.auth_cookie_name in c.cookies
        with SessionLocal() as s:
            assert s.query(User).filter_by(username="flowuser").one().auth_source == "oidc"

    def test_callback_rejects_bad_state(monkeypatch):
        _enable_oidc()
        monkeypatch.setattr(oidc, "discovery", lambda: _DISCO)
        c = TestClient(app)
        c.get("/oidc/login?next=/", follow_redirects=False)
        r = c.get("/oidc/callback?code=x&state=WRONG", follow_redirects=False)
        assert r.status_code == 303 and "/login?error" in r.headers["location"]

    # ------------------------------------------------------------------ YONDER-143
    def test_subject_and_username_matching_two_accounts_prefers_subject():
        """Subject on one account, username on another used to raise
        MultipleResultsFound (a 500 on /oidc/callback)."""
        with SessionLocal() as s:
            s.query(User).filter(User.username.in_(["renamed", "taken"])).delete()
            s.commit()
            s.add_all([User(username="renamed", auth_source="oidc", external_subject="oidc:s143"),
                       User(username="taken", password_hash=authn.hash_password("x"),
                            auth_source="local")])
            s.commit()
            u = authn.provision_oidc_user(s, sub="s143", username="taken")
            assert u.username == "renamed"
            assert s.query(User).filter_by(username="taken").one().external_subject is None
            s.query(User).filter(User.username.in_(["renamed", "taken"])).delete()
            s.commit()

    def test_username_bound_to_another_subject_is_refused():
        with SessionLocal() as s:
            s.query(User).filter_by(username="bound").delete(); s.commit()
            s.add(User(username="bound", auth_source="oidc", external_subject="oidc:original"))
            s.commit()
            try:
                authn.provision_oidc_user(s, sub="impostor", username="bound")
                raise AssertionError("expected SSOLinkConflict")
            except authn.SSOLinkConflict:
                pass
            s.query(User).filter_by(username="bound").delete(); s.commit()

    def test_proxy_linked_account_is_taken_over_by_sso():
        with SessionLocal() as s:
            s.query(User).filter_by(username="proxied").delete(); s.commit()
            s.add(User(username="proxied", auth_source="proxy", external_subject="proxy:proxied"))
            s.commit()
            u = authn.provision_oidc_user(s, sub="p1", username="proxied")
            assert u.external_subject == "oidc:p1"
            s.query(User).filter_by(username="proxied").delete(); s.commit()

    def test_callback_conflict_fails_cleanly(monkeypatch):
        _enable_oidc()
        monkeypatch.setattr(oidc, "discovery", lambda: _DISCO)
        monkeypatch.setattr(oidc, "exchange_code",
                            lambda code, uri, verifier: {"id_token": "h.p.s"})
        monkeypatch.setattr(oidc, "decode_id_token",
                            lambda t: {"sub": "other", "preferred_username": "cbbound"})
        monkeypatch.setattr(oidc, "validate_claims", lambda claims, nonce: None)
        with SessionLocal() as s:
            s.query(User).filter_by(username="cbbound").delete()
            s.add(User(username="cbbound", auth_source="oidc", external_subject="oidc:first"))
            s.commit()
        c = TestClient(app)
        r = c.get("/oidc/login", follow_redirects=False)
        state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
        cb = c.get(f"/oidc/callback?code=x&state={state}", follow_redirects=False)
        assert cb.status_code == 303 and "/login?error" in cb.headers["location"]
        with SessionLocal() as s:
            s.query(User).filter_by(username="cbbound").delete(); s.commit()

    # ------------------------------------------------------------------ YONDER-145
    def _sso_client(username):
        """A signed-in, freshly SSO-provisioned user (sharing_prompt on, no traveller)."""
        with SessionLocal() as s:
            s.query(User).filter_by(username=username).delete(); s.commit()
            u = authn.provision_oidc_user(s, sub=f"sub-{username}", username=username)
            c = TestClient(app)
            c.cookies.set(settings.auth_cookie_name, authn.issue_web_token(u))
            return c

    def _cleanup(usernames, travellers):
        with SessionLocal() as s:
            s.query(User).filter(User.username.in_(usernames)).delete()
            s.query(TravelerIdentity).filter(
                TravelerIdentity.display_name.in_(travellers)).delete()
            s.commit()

    def test_first_sso_sign_in_never_claims_an_existing_traveller():
        """D-204 (was YONDER-145's unclaimed list): self-service only adds a new
        traveller. Existing ones, claimed or not, are neither offered nor
        accepted; an admin links them from the Users page."""
        settings.auth_required = True
        _cleanup(["t145a", "t145owner"], ["T145 Free", "T145 Taken"])
        try:
            with SessionLocal() as s:
                free = TravelerIdentity(display_name="T145 Free", kind="guest")
                taken = TravelerIdentity(display_name="T145 Taken", kind="guest")
                s.add_all([free, taken]); s.flush()
                s.add(User(username="t145owner", auth_source="local", traveler_id=taken.id))
                s.query(User).filter(User.traveler_id == free.id).update(
                    {User.traveler_id: None})
                s.commit()
                free_id, taken_id = free.id, taken.id
            c = _sso_client("t145a")
            page = c.get("/account/sharing").text
            assert "Which traveller are you?" in page
            assert "T145 Free" not in page and "T145 Taken" not in page
            for tid in (taken_id, free_id):          # refused server-side, either way
                r = c.post("/account/sharing", follow_redirects=False,
                           data={"choice": "share", "traveler_id": str(tid)})
                assert "err=" in r.headers["location"]
            # the same name, typed in, links nothing (no back door by name). D-250:
            # it asks "is that you?" instead of an error, and the sign-in carries on.
            r = c.post("/account/sharing", follow_redirects=False,
                       data={"choice": "share", "new_traveler": "t145 free"})
            assert r.status_code == 200 and "Is that you?" in r.text
            with SessionLocal() as s:
                u = s.query(User).filter_by(username="t145a").one()
                assert u.traveler_id is None and u.requested_traveler_id is None
                assert u.sharing_prompt is False          # the sharing answer was kept
        finally:
            settings.auth_required = False
            _cleanup(["t145a", "t145owner"], ["T145 Free", "T145 Taken"])

    def test_first_sso_sign_in_can_create_or_skip_a_traveller():
        settings.auth_required = True
        _cleanup(["t145b", "t145c"], ["T145 New"])
        try:
            c = _sso_client("t145b")
            c.post("/account/sharing", data={"choice": "share", "new_traveler": " T145 New "})
            with SessionLocal() as s:
                u = s.query(User).filter_by(username="t145b").one()
                t = s.get(TravelerIdentity, u.traveler_id)
                assert t.display_name == "T145 New" and t.kind == "guest"
            # a duplicate name asks "is that you?" rather than 500ing on the unique
            # index, and links nothing (D-250)
            c2 = _sso_client("t145c")
            r = c2.post("/account/sharing", follow_redirects=False,
                        data={"choice": "share", "new_traveler": "t145 new"})
            assert r.status_code == 200 and "Is that you?" in r.text
            # skipping (both empty) still answers the sharing prompt
            c2.post("/account/sharing", data={"choice": "share"})
            with SessionLocal() as s:
                u = s.query(User).filter_by(username="t145c").one()
                assert u.traveler_id is None and u.sharing_prompt is False
            # …and the standalone page links it later
            assert "Which traveller are you?" in c2.get("/account/traveller").text
            c2.post("/account/traveller", data={"new_traveler": "T145 Later"})
            with SessionLocal() as s:
                assert s.query(User).filter_by(username="t145c").one().traveler_id is not None
        finally:
            settings.auth_required = False
            _cleanup(["t145b", "t145c"], ["T145 New", "T145 Later"])

    # ------------------------------------------------------------------ YONDER-164
    _PUBLIC, _LAN = "yonder.example.net", "rundere.home.example"

    def _per_host(monkeypatch, hosts="yonder.example.net", force="yonder.example.net"):
        _enable_oidc()
        monkeypatch.setattr(oidc, "discovery", lambda: _DISCO)
        monkeypatch.setattr(settings, "oidc_hosts", hosts)
        monkeypatch.setattr(settings, "oidc_force_hosts", force)
        monkeypatch.setattr(settings, "oidc_redirect_url", "")

    def test_forced_host_sends_login_straight_to_sso(monkeypatch):
        _per_host(monkeypatch)
        c = TestClient(app, base_url=f"https://{_PUBLIC}")
        r = c.get("/login?next=/trips", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/oidc/login?next=%2Ftrips"
        r = c.get("/oidc/login?next=/trips", follow_redirects=False)
        q = parse_qs(urlparse(r.headers["location"]).query)
        # the callback follows the host the user came in on
        assert q["redirect_uri"] == [f"https://{_PUBLIC}/oidc/callback"]

    def test_an_invitation_survives_sso_and_stays_from_the_provider(monkeypatch):
        """SPEC-14 §3: it is after the "#", which a browser adds to every redirect that has
        none of its own. So the way there isn't one unbroken row of redirects."""
        _per_host(monkeypatch)
        c = TestClient(app, base_url=f"https://{_PUBLIC}", follow_redirects=False)
        r = c.get("/login?next=/trips/join")
        assert r.status_code == 200 and "login_keep.js" in r.text
        assert 'name="next" value="/trips/join"' in r.text and 'name="password"' not in r.text
        assert "/oidc/login?next=/trips/join" in r.text
        r = c.get("/oidc/login?next=/trips/join")
        assert r.status_code == 303 and r.headers["location"].endswith("#")

    def test_callback_ignores_the_host_headers_port_and_case(monkeypatch):
        """YONDER-234: `Host: name:443` passes the hostname allowlist, but the
        redirect_uri must still be the registered one (no ":443"), and the token
        exchange must send the same URI."""
        _per_host(monkeypatch)
        c = TestClient(app, base_url=f"https://{_PUBLIC}")
        for host in (f"{_PUBLIC}:443", _PUBLIC.upper()):
            r = c.get("/oidc/login", headers={"Host": host}, follow_redirects=False)
            q = parse_qs(urlparse(r.headers["location"]).query)
            assert q["redirect_uri"] == [f"https://{_PUBLIC}/oidc/callback"], host
        # plain http drops :80; a real non-default port (a dev server) is kept
        r = TestClient(app, base_url=f"http://{_PUBLIC}:80").get(
            "/oidc/login", follow_redirects=False)
        q = parse_qs(urlparse(r.headers["location"]).query)
        assert q["redirect_uri"] == [f"http://{_PUBLIC}/oidc/callback"]
        r = TestClient(app, base_url=f"http://{_PUBLIC}:8000").get(
            "/oidc/login", follow_redirects=False)
        q = parse_qs(urlparse(r.headers["location"]).query)
        assert q["redirect_uri"] == [f"http://{_PUBLIC}:8000/oidc/callback"]

    def test_forced_host_after_sso_error_shows_retry_without_password_form(monkeypatch):
        _per_host(monkeypatch)
        page = TestClient(app, base_url=f"https://{_PUBLIC}").get(
            "/login?error=SSO+sign-in+failed").text
        assert "Sign in with" in page and 'name="password"' not in page
        assert "/forgot" not in page

    def test_forced_host_refuses_password_paths(monkeypatch):
        _per_host(monkeypatch)
        monkeypatch.setattr(settings, "auth_registration_open", True)
        c = TestClient(app, base_url=f"https://{_PUBLIC}")
        r = c.post("/login", data={"username": "x", "password": "y", "next": "/"},
                   follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/oidc/login")
        for path in ("/register", "/forgot"):
            r = c.get(path, follow_redirects=False)
            assert r.status_code == 303 and r.headers["location"] == "/login", path
        r = c.post("/forgot", data={"identifier": "x"}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login"
        # an emailed reset link still opens (it's built from TX_PUBLIC_BASE_URL)
        assert c.get("/reset/not-a-real-token").status_code == 200

    def test_api_password_login_blocked_only_when_opted_in(monkeypatch):
        _per_host(monkeypatch)
        c = TestClient(app, base_url=f"https://{_PUBLIC}")
        body = {"username": "nobody-164", "password": "wrong"}
        assert c.post("/api/v1/auth/login", json=body).status_code == 401   # still tried
        monkeypatch.setattr(settings, "oidc_force_api_login", True)
        assert c.post("/api/v1/auth/login", json=body).status_code == 403
        # the LAN host is unaffected either way
        lan = TestClient(app, base_url=f"http://{_LAN}")
        assert lan.post("/api/v1/auth/login", json=body).status_code == 401

    # ------------------------------------------------------------------ YONDER-180
    def test_auth_methods_per_host(monkeypatch):
        """/api/v1/auth/methods answers for the host it was asked on, unsigned-in:
        SSO-forced on the public host, password-only on the LAN host."""
        _per_host(monkeypatch)
        monkeypatch.setattr(settings, "oidc_display_name", "Authentik")
        monkeypatch.setattr(settings, "auth_required", True)
        pub = TestClient(app, base_url=f"https://{_PUBLIC}").get("/api/v1/auth/methods")
        assert pub.status_code == 200
        m = pub.json()
        assert (m["sso"], m["sso_forced"], m["sso_name"]) == (True, True, "Authentik")
        assert m["password"] is True and m["oauth"] is True     # app login not opted out
        assert m["version"] == settings.app_version
        lan = TestClient(app, base_url=f"http://{_LAN}").get("/api/v1/auth/methods").json()
        assert (lan["sso"], lan["sso_forced"], lan["sso_name"]) == (False, False, None)
        assert lan["password"] is True

    def test_auth_methods_mirror_the_api_login_opt_out(monkeypatch):
        """password=false exactly when /api/v1/auth/login would answer 403."""
        _per_host(monkeypatch)
        monkeypatch.setattr(settings, "oidc_force_api_login", True)
        c = TestClient(app, base_url=f"https://{_PUBLIC}")
        assert c.get("/api/v1/auth/methods").json()["password"] is False
        assert c.post("/api/v1/auth/login",
                      json={"username": "x", "password": "y"}).status_code == 403

    def test_auth_methods_ignores_a_forwarded_host(monkeypatch):
        """A client can't talk the endpoint into another host's answer."""
        _per_host(monkeypatch)
        lan = TestClient(app, base_url=f"http://{_LAN}")
        m = lan.get("/api/v1/auth/methods",
                    headers={"X-Forwarded-Host": _PUBLIC}).json()
        assert m["sso_forced"] is False

    def test_lan_host_is_password_only_when_not_listed(monkeypatch):
        _per_host(monkeypatch)
        c = TestClient(app, base_url=f"http://{_LAN}")
        page = c.get("/login").text
        assert 'name="password"' in page and "Sign in with" not in page
        r = c.get("/oidc/login", follow_redirects=False)
        assert "/login?error" in r.headers["location"]

    def test_sso_offered_on_both_hosts_but_forced_on_one(monkeypatch):
        _per_host(monkeypatch, hosts="", force=_PUBLIC)
        page = TestClient(app, base_url=f"http://{_LAN}").get("/login").text
        assert 'name="password"' in page and "Sign in with" in page
        r = TestClient(app, base_url=f"http://{_LAN}").get("/oidc/login", follow_redirects=False)
        assert urlparse(r.headers["location"]).netloc == "idp.test"
